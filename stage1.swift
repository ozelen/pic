// Stage 1: Apple aesthetic score + feature print per thumbnail -> SQLite, then near-duplicate groups.
//   build:  swiftc -O -sdk /Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk -o stage1 stage1.swift
//   ./stage1 score  data/thumbs data/moments.db      (resumable: skips hashes already in the db)
//   ./stage1 labels data/thumbs data/moments.db       (Apple's classifier labels per photo, resumable)
//   ./stage1 focus  data/thumbs data/moments.db [album] (is the person in focus; sets photos.soft, resumable)
//   ./stage1 similar data/moments.db some.jpg 20      (cosine, hash, score, best)
//   ./stage1 dedupe data/moments.db [maxDistance] [windowSeconds]   (defaults 0.35, 120; tune on your own bursts)
import Accelerate
import Foundation
import SQLite3
import Vision

let TRANSIENT = unsafeBitCast(-1, to: sqlite3_destructor_type.self)

func open(_ path: String) -> OpaquePointer {
  var db: OpaquePointer?
  guard sqlite3_open(path, &db) == SQLITE_OK else { fatalError("cannot open \(path)") }
  sqlite3_exec(db, """
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS photos(
      hash TEXT PRIMARY KEY,   -- PhotoPrism file hash (thumbnail filename prefix)
      score REAL,              -- Apple overallScore, -1..1
      utility INT,             -- 1 = screenshot/receipt/document-like
      fp BLOB,                 -- Vision feature print, float32
      grp INT,                 -- near-duplicate group (hash rowid of its best member)
      best INT,                -- 1 = highest score in its group
      err TEXT);
    CREATE INDEX IF NOT EXISTS photos_grp ON photos(grp);
    """, nil, nil, nil)
  for c in ["sharp REAL", "subj REAL", "bg REAL", "soft INT"] { sqlite3_exec(db, "ALTER TABLE photos ADD COLUMN \(c)", nil, nil, nil) }   // focus check
  return db!
}

func score(dir: String, dbPath: String) async {
  let db = open(dbPath)
  var done = Set<String>()
  var q: OpaquePointer?
  sqlite3_prepare_v2(db, "SELECT hash FROM photos", -1, &q, nil)
  while sqlite3_step(q) == SQLITE_ROW { done.insert(String(cString: sqlite3_column_text(q, 0))) }
  sqlite3_finalize(q)

  var todo: [(String, URL)] = []
  let files = FileManager.default.enumerator(at: URL(fileURLWithPath: dir), includingPropertiesForKeys: nil)!
  for case let u as URL in files where u.lastPathComponent.hasSuffix("_720x720_fit.jpg") {
    let hash = String(u.lastPathComponent.prefix { $0 != "_" })
    if !done.contains(hash) { todo.append((hash, u)) }
  }
  print("\(done.count) already scored, \(todo.count) to do")

  var ins: OpaquePointer?
  sqlite3_prepare_v2(db, "INSERT OR REPLACE INTO photos(hash,score,utility,fp,err) VALUES(?,?,?,?,?)", -1, &ins, nil)
  sqlite3_exec(db, "BEGIN", nil, nil, nil)
  let start = Date()
  var n = 0, next = 0

  typealias R = (hash: String, score: Float?, utility: Bool, fp: Data?, err: String?)
  await withTaskGroup(of: R.self) { group in
    func add() {
      guard next < todo.count else { return }
      let (hash, url) = todo[next]; next += 1
      group.addTask {
        do {
          let a = try await CalculateImageAestheticsScoresRequest().perform(on: url)
          let f = try await GenerateImageFeaturePrintRequest().perform(on: url)
          return (hash, a.overallScore, a.isUtility, f.data, nil)
        } catch { return (hash, nil, false, nil, "\(error)") }
      }
    }
    for _ in 0..<ProcessInfo.processInfo.activeProcessorCount { add() }
    for await r in group {
      sqlite3_bind_text(ins, 1, r.hash, -1, TRANSIENT)
      if let s = r.score { sqlite3_bind_double(ins, 2, Double(s)) } else { sqlite3_bind_null(ins, 2) }
      sqlite3_bind_int(ins, 3, r.utility ? 1 : 0)
      if let fp = r.fp { _ = fp.withUnsafeBytes { sqlite3_bind_blob(ins, 4, $0.baseAddress, Int32(fp.count), TRANSIENT) } }
      else { sqlite3_bind_null(ins, 4) }
      if let e = r.err { sqlite3_bind_text(ins, 5, e, -1, TRANSIENT) } else { sqlite3_bind_null(ins, 5) }
      sqlite3_step(ins); sqlite3_reset(ins)
      n += 1
      if n % 500 == 0 {
        sqlite3_exec(db, "COMMIT; BEGIN", nil, nil, nil)
        let rate = Double(n) / Date().timeIntervalSince(start)
        print("\(n)/\(todo.count)  \(Int(rate))/s  eta \(Int(Double(todo.count - n) / rate / 60)) min")
      }
      add()
    }
  }
  sqlite3_exec(db, "COMMIT", nil, nil, nil)
  sqlite3_finalize(ins); sqlite3_close(db)
  print("scored \(n) in \(Int(Date().timeIntervalSince(start)))s")
}

// Near-duplicates = look alike AND taken within `window` seconds of the group's first frame.
// Leader clustering in time order: each photo joins the most similar open group or starts one.
// Comparing against the group's first frame (not the previous one) stops a long shoot chaining into one group.
func dedupe(dbPath: String, maxDistance: Float, window: Int64) {
  let db = open(dbPath)
  var q: OpaquePointer?
  sqlite3_prepare_v2(db, """
    SELECT p.rowid, p.score - 2 * COALESCE(p.soft, 0), p.fp,   -- a frame that missed focus never wins its group
           (SELECT CAST(strftime('%s', min(NULLIF(f.taken_at,''))) AS INTEGER) FROM files f WHERE f.hash = p.hash) ts
    FROM photos p WHERE p.fp IS NOT NULL ORDER BY ts, p.rowid
    """, -1, &q, nil)
  var ids: [Int64] = [], scores: [Float] = [], m: [Float] = [], ts: [Int64?] = []
  var dim = 0
  while sqlite3_step(q) == SQLITE_ROW {
    let bytes = Int(sqlite3_column_bytes(q, 2))
    if dim == 0 { dim = bytes / 4 }
    guard bytes == dim * 4 else { continue }
    ids.append(sqlite3_column_int64(q, 0))
    scores.append(Float(sqlite3_column_double(q, 1)))
    ts.append(sqlite3_column_type(q, 3) == SQLITE_NULL ? nil : sqlite3_column_int64(q, 3))
    var v = [Float](repeating: 0, count: dim)
    memcpy(&v, sqlite3_column_blob(q, 2), bytes)
    var norm: Float = 0
    vDSP_svesq(v, 1, &norm, vDSP_Length(dim))
    var inv = 1 / max(norm.squareRoot(), 1e-9)
    vDSP_vsmul(v, 1, &inv, &v, 1, vDSP_Length(dim))
    m.append(contentsOf: v)
  }
  sqlite3_finalize(q)
  let n = ids.count
  print("\(n) vectors, dim \(dim), max distance \(maxDistance), window \(window)s")

  // unit vectors: distance² = 2 - 2·cos, so compare cosine against a threshold
  let minCos = 1 - maxDistance * maxDistance / 2
  var seed = Array(0..<n)      // index of each photo's group leader
  var open: [Int] = []         // leaders still inside the time window
  m.withUnsafeBufferPointer { p in
    for i in 0..<n {
      guard let t = ts[i] else { continue }   // no capture time: stays its own group
      open.removeAll { t - ts[$0]! > window }
      var bestSeed = -1, bestCos = minCos
      for s in open {
        var c: Float = 0
        vDSP_dotpr(p.baseAddress! + i * dim, 1, p.baseAddress! + s * dim, 1, &c, vDSP_Length(dim))
        if c >= bestCos { bestCos = c; bestSeed = s }
      }
      if bestSeed >= 0 { seed[i] = bestSeed } else { open.append(i) }
    }
  }

  var bestOf: [Int: Int] = [:], size: [Int: Int] = [:]
  for i in 0..<n {
    let r = seed[i]
    size[r, default: 0] += 1
    if let b = bestOf[r] { if scores[i] > scores[b] { bestOf[r] = i } } else { bestOf[r] = i }
  }
  var up: OpaquePointer?
  sqlite3_prepare_v2(db, "UPDATE photos SET grp=?, best=? WHERE rowid=?", -1, &up, nil)
  sqlite3_exec(db, "BEGIN", nil, nil, nil)
  for i in 0..<n {
    let b = bestOf[seed[i]]!
    sqlite3_bind_int64(up, 1, ids[b]); sqlite3_bind_int(up, 2, b == i ? 1 : 0); sqlite3_bind_int64(up, 3, ids[i])
    sqlite3_step(up); sqlite3_reset(up)
  }
  sqlite3_exec(db, "COMMIT", nil, nil, nil)
  sqlite3_finalize(up); sqlite3_close(db)
  let multi = size.values.filter { $0 > 1 }
  print("\(bestOf.count) groups; \(multi.count) with duplicates covering \(multi.reduce(0, +)) photos; largest \(multi.max() ?? 1)")
}

// Apple's built-in image classifier (landscape, mountain, people, ...) per thumbnail. Local and free; resumable.
func labels(dir: String, dbPath: String) async {
  let db = open(dbPath)
  sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS labels(hash TEXT PRIMARY KEY, json TEXT)", nil, nil, nil)   // json: {label: confidence}
  var done = Set<String>()
  var q: OpaquePointer?
  sqlite3_prepare_v2(db, "SELECT hash FROM labels", -1, &q, nil)
  while sqlite3_step(q) == SQLITE_ROW { done.insert(String(cString: sqlite3_column_text(q, 0))) }
  sqlite3_finalize(q)
  var todo: [(String, URL)] = []
  let files = FileManager.default.enumerator(at: URL(fileURLWithPath: dir), includingPropertiesForKeys: nil)!
  while let u = files.nextObject() as? URL {
    guard u.lastPathComponent.hasSuffix("_720x720_fit.jpg") else { continue }
    let hash = String(u.lastPathComponent.prefix { $0 != "_" })
    if !done.contains(hash) { todo.append((hash, u)) }
  }
  print("\(done.count) already labelled, \(todo.count) to do")
  var ins: OpaquePointer?
  sqlite3_prepare_v2(db, "INSERT OR REPLACE INTO labels(hash, json) VALUES(?,?)", -1, &ins, nil)
  sqlite3_exec(db, "BEGIN", nil, nil, nil)
  let start = Date()
  var n = 0, next = 0
  await withTaskGroup(of: (String, String).self) { group in
    func add() {
      guard next < todo.count else { return }
      let (hash, url) = todo[next]; next += 1
      group.addTask {
        guard let obs = try? await ClassifyImageRequest().perform(on: url) else { return (hash, "{}") }
        let kept = obs.filter { $0.confidence >= 0.3 }.map { "\"\($0.identifier)\":\(String(format: "%.2f", $0.confidence))" }
        return (hash, "{" + kept.joined(separator: ",") + "}")
      }
    }
    for _ in 0..<ProcessInfo.processInfo.activeProcessorCount { add() }
    for await (hash, json) in group {
      sqlite3_bind_text(ins, 1, hash, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self))
      sqlite3_bind_text(ins, 2, json, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self))
      sqlite3_step(ins); sqlite3_reset(ins)
      n += 1
      if n % 2000 == 0 {
        sqlite3_exec(db, "COMMIT; BEGIN", nil, nil, nil)
        let rate = Double(n) / Date().timeIntervalSince(start)
        print("\(n)/\(todo.count)  \(Int(rate))/s  eta \(Int(Double(todo.count - n) / rate / 60)) min")
      }
      add()
    }
  }
  sqlite3_exec(db, "COMMIT", nil, nil, nil)
  sqlite3_finalize(ins); sqlite3_close(db)
  print("labelled \(n) in \(Int(Date().timeIntervalSince(start)))s")
}

// Focus check per thumbnail. sharp = 99th percentile of |Laplacian| over the frame; subj = the same inside the person
// mask, bg = outside it (both NULL when there is no person). soft = 1 when the frame is blurred or focus missed the person.
// ponytail: 720px thumbnails catch a missed subject, not a slightly soft eye; feed larger previews if that starts to matter.
let SOFT = "subj < 12 OR (subj < 20 AND subj < bg * 0.4) OR (subj IS NULL AND sharp < 25)"   // last term: nobody detected and nothing sharp anywhere; tuned by eye on the 2026-11 Tenerife shoot (826 people photos, 12 soft)

func p99(_ v: inout [Float]) -> Float? { guard v.count > 2000 else { return nil }; v.sort(); return v[v.count * 99 / 100] }

func focusOf(_ url: URL) -> (Float, Float?, Float?)? {
  guard let src = CGImageSourceCreateWithURL(url as CFURL, nil), let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return nil }
  let w = img.width, h = img.height
  var g = [UInt8](repeating: 0, count: w * h)
  guard let ctx = CGContext(data: &g, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w,
                            space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue) else { return nil }
  ctx.draw(img, in: CGRect(x: 0, y: 0, width: w, height: h))
  let req = VNGeneratePersonSegmentationRequest()
  req.qualityLevel = .balanced; req.outputPixelFormat = kCVPixelFormatType_OneComponent8
  let human = VNDetectHumanRectanglesRequest()   // the mask alone also fires on cats and rocks
  human.upperBodyOnly = false
  try? VNImageRequestHandler(cgImage: img).perform([req, human])
  let mask = (human.results ?? []).isEmpty ? nil : req.results?.first?.pixelBuffer
  if let m = mask { CVPixelBufferLockBaseAddress(m, .readOnly) }
  defer { if let m = mask { CVPixelBufferUnlockBaseAddress(m, .readOnly) } }
  let mw = mask.map(CVPixelBufferGetWidth) ?? 0, mh = mask.map(CVPixelBufferGetHeight) ?? 0, mrow = mask.map(CVPixelBufferGetBytesPerRow) ?? 0
  let mp = mask.flatMap(CVPixelBufferGetBaseAddress)?.assumingMemoryBound(to: UInt8.self)
  func person(_ x: Int, _ y: Int) -> UInt8 { mp![min(max(y, 0), h - 1) * mh / h * mrow + min(max(x, 0), w - 1) * mw / w] }
  let k = max(w, h) / 60   // stay this far from the mask edge, so neither side borrows the other's detail
  var all: [Float] = [], subj: [Float] = [], bg: [Float] = []
  all.reserveCapacity(w * h)
  for y in 1..<(h - 1) { for x in 1..<(w - 1) {
    let i = y * w + x
    let l = Float(abs(4 * Int(g[i]) - Int(g[i - 1]) - Int(g[i + 1]) - Int(g[i - w]) - Int(g[i + w])))
    all.append(l)
    guard mp != nil else { continue }
    let near = [person(x, y), person(x - k, y), person(x + k, y), person(x, y - k), person(x, y + k)]
    if near.min()! > 200 { subj.append(l) } else if near.max()! < 50 { bg.append(l) }
  } }
  guard let a = p99(&all) else { return nil }
  return (a, p99(&subj), p99(&bg))
}

func focus(dir: String, dbPath: String, album: String?) {
  let db = open(dbPath)
  var q: OpaquePointer?
  sqlite3_prepare_v2(db, "SELECT hash FROM photos WHERE sharp IS NULL AND err IS NULL"
    + (album == nil ? "" : " AND hash IN (SELECT hash FROM album_items WHERE album LIKE ?)"), -1, &q, nil)
  if let al = album { sqlite3_bind_text(q, 1, al, -1, TRANSIENT) }
  var todo: [String] = []
  while sqlite3_step(q) == SQLITE_ROW { todo.append(String(cString: sqlite3_column_text(q, 0))) }
  sqlite3_finalize(q)
  print("\(todo.count) to check")
  var up: OpaquePointer?
  sqlite3_prepare_v2(db, "UPDATE photos SET sharp=?, subj=?, bg=? WHERE hash=?", -1, &up, nil)
  let start = Date()
  for from in stride(from: 0, to: todo.count, by: 2000) {
    let part = Array(todo[from..<min(from + 2000, todo.count)])
    var res = [(Float, Float?, Float?)?](repeating: nil, count: part.count)
    res.withUnsafeMutableBufferPointer { out in
      let o = out.baseAddress!
      DispatchQueue.concurrentPerform(iterations: part.count) { i in
        let c = Array(part[i])
        o[i] = focusOf(URL(fileURLWithPath: "\(dir)/\(c[0])/\(c[1])/\(c[2])/\(part[i])_720x720_fit.jpg"))
      }
    }
    sqlite3_exec(db, "BEGIN", nil, nil, nil)
    for (hash, r) in zip(part, res) {
      guard let r = r else { continue }   // no thumbnail yet: stays NULL, picked up next run
      sqlite3_bind_double(up, 1, Double(r.0))
      if let s = r.1 { sqlite3_bind_double(up, 2, Double(s)) } else { sqlite3_bind_null(up, 2) }
      if let b = r.2 { sqlite3_bind_double(up, 3, Double(b)) } else { sqlite3_bind_null(up, 3) }
      sqlite3_bind_text(up, 4, hash, -1, TRANSIENT)
      sqlite3_step(up); sqlite3_reset(up)
    }
    sqlite3_exec(db, "COMMIT", nil, nil, nil)
    print("\(min(from + 2000, todo.count))/\(todo.count)  \(Int(Date().timeIntervalSince(start)))s")
  }
  sqlite3_finalize(up)
  sqlite3_exec(db, "UPDATE photos SET soft = (\(SOFT)) WHERE sharp IS NOT NULL", nil, nil, nil)
  sqlite3_close(db)
}

// Photos that look most like a given image (any size), by feature-print cosine. Local and free.
func similar(dbPath: String, image: String, limit: Int) async {
  guard let f = try? await GenerateImageFeaturePrintRequest().perform(on: URL(fileURLWithPath: image)) else { print("cannot read \(image)"); return }
  var qv = [Float](repeating: 0, count: f.data.count / 4)
  _ = qv.withUnsafeMutableBytes { f.data.copyBytes(to: $0) }
  let dim = qv.count
  var qn: Float = 0; vDSP_svesq(qv, 1, &qn, vDSP_Length(dim)); qn = qn.squareRoot()
  let db = open(dbPath)
  var q: OpaquePointer?
  sqlite3_prepare_v2(db, "SELECT hash, score, best, fp FROM photos WHERE fp IS NOT NULL", -1, &q, nil)
  var hits: [(Float, String, Double, Int32)] = []
  var v = [Float](repeating: 0, count: dim)
  while sqlite3_step(q) == SQLITE_ROW {
    guard Int(sqlite3_column_bytes(q, 3)) == dim * 4 else { continue }
    memcpy(&v, sqlite3_column_blob(q, 3), dim * 4)
    var dot: Float = 0, n: Float = 0
    vDSP_dotpr(qv, 1, v, 1, &dot, vDSP_Length(dim)); vDSP_svesq(v, 1, &n, vDSP_Length(dim))
    hits.append((dot / (qn * n.squareRoot() + 1e-9), String(cString: sqlite3_column_text(q, 0)), sqlite3_column_double(q, 1), sqlite3_column_int(q, 2)))
  }
  sqlite3_finalize(q); sqlite3_close(db)
  for h in hits.sorted(by: { $0.0 > $1.0 }).prefix(limit) { print(String(format: "%.3f\t%@\t%.2f\t%d", h.0, h.1, h.2, h.3)) }
}

let a = CommandLine.arguments
switch a.count > 1 ? a[1] : "" {
case "score" where a.count == 4: await score(dir: a[2], dbPath: a[3])
case "dedupe" where a.count >= 3: dedupe(dbPath: a[2], maxDistance: a.count > 3 ? Float(a[3])! : 0.35, window: a.count > 4 ? Int64(a[4])! : 120)
case "focus" where a.count >= 4: focus(dir: a[2], dbPath: a[3], album: a.count > 4 ? a[4] : nil)
case "labels" where a.count == 4: await labels(dir: a[2], dbPath: a[3])
case "similar" where a.count >= 4: await similar(dbPath: a[2], image: a[3], limit: a.count > 4 ? Int(a[4])! : 20)
default: print("usage: stage1 score <thumbs-dir> <db> | stage1 dedupe <db> [maxDistance] [windowSeconds] | stage1 labels <thumbs-dir> <db> | stage1 focus <thumbs-dir> <db> [album] | stage1 similar <db> <image> [n]")
}
