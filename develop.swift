// RAW develop with Core Image: neutral decode, and Photos-style auto-enhance.
//   build: swiftc -O -sdk /Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk -o develop develop.swift
//   ./develop in.cr3 out-dir     -> out-dir/<name>.neutral.jpg and <name>.auto.jpg (full resolution, sRGB)
//   ./develop in.cr3 out-dir <exposureEV> <boost 0..1> <kelvinShift> <highlights 0..1>  -> also <name>.look.jpg
//   (a "look" = a few RAW-level numbers; e.g. backlit sunrise: -1.2 0.6 1200 0.2)
//   ./develop in.cr3 out-dir auto <scene> ['<edits json>']
//     -> <name>.fix.jpg (full size) and <name>.view.jpg (1280px): measured exposure + shadows + contrast, Apple's level;
//        the brightness target depends on <scene> (daylight overcast golden_hour backlit_sun night dark_subject high_key,
//        named by the vision model); the optional edits json holds per-photo corrections and the crop.
//     edits may carry "art": {"name": "dramatic", "steps": [ ... ]} -> <name>.<art name>.jpg and .<art name>.view.jpg
//     instead of fix/view. A step is a set of adjustments, optionally limited by a mask:
//       adjustments: ev, highlights (-1..0 recovers), shadows (0..1 lifts), warmth, tint, contrast, saturation, vibrance,
//                    clarity (local contrast), curve [[x,y] x5], bw [r,g,b] mix, tone_shadows / tone_highlights "#rrggbb"
//                    (+ tone_strength), vignette (0..1)
//       mask: {"type": "linear", "from": [x,y], "to": [x,y]}  0 at from, full at to (fractions, origin top-left)
//             {"type": "radial", "center": [x,y], "radius": 0..1, "feather": 0..1}
//             {"type": "subject"}  the foreground, found by Vision
//             any of them plus "min"/"max" (display luminance 0..1, "feather") and "invert": true
//       "show": true writes the mask itself, to check it
//   No generative edits: every step is an adjustment (global or masked) or a geometric crop, so the result stays stock-safe.
import CoreImage
import Foundation
import Vision

let a = CommandLine.arguments
extension Array { subscript(safe i: Int) -> Element? { i < count ? self[i] : nil } }
guard a.count == 3 || a.count == 7 || ((a.count == 5 || a.count == 6) && a[3] == "auto") else { print("usage: develop <raw-file> <out-dir>"); exit(1) }
let src = URL(fileURLWithPath: a[1]), outDir = URL(fileURLWithPath: a[2])
guard let raw = CIRAWFilter(imageURL: src), let neutral = raw.outputImage else { print("cannot decode \(a[1])"); exit(1) }
let ctx = CIContext()
let srgb = CGColorSpace(name: CGColorSpace.sRGB)!
let opts: [CIImageRepresentationOption: Any] = [CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String): 0.92]
func write(_ img: CIImage, _ suffix: String) throws {
  let out = outDir.appendingPathComponent(src.deletingPathExtension().lastPathComponent + ".\(suffix).jpg")
  try ctx.writeJPEGRepresentation(of: img, to: out, colorSpace: srgb, options: opts)
  print(out.path)
}
// sRGB-encoded luminance percentiles of an image, measured on a small render
func percentiles(_ img: CIImage, _ ps: [Double]) -> [Double] {
  let e = img.extent, w = Int(e.width), h = Int(e.height)
  var px = [UInt8](repeating: 0, count: w * h * 4)
  ctx.render(img, toBitmap: &px, rowBytes: w * 4, bounds: e, format: .RGBA8, colorSpace: srgb)
  var hist = [Int](repeating: 0, count: 256)
  for i in stride(from: 0, to: px.count, by: 4) { hist[(Int(px[i]) * 54 + Int(px[i + 1]) * 183 + Int(px[i + 2]) * 19) >> 8] += 1 }
  return ps.map { p in
    var acc = 0
    for (v, n) in hist.enumerated() { acc += n; if Double(acc) >= p * Double(w * h) { return Double(v) / 255 } }
    return 1
  }
}

// ---- art: masked adjustments on the developed image ----
let lumaRow = CIVector(x: 0.2126, y: 0.7152, z: 0.0722, w: 0)
func gray(_ i: CIImage) -> CIImage {   // display-referred luminance in all three channels
  i.applyingFilter("CILinearToSRGBToneCurve").applyingFilter("CIColorMatrix", parameters: ["inputRVector": lumaRow, "inputGVector": lumaRow, "inputBVector": lumaRow])
}
func ramp(_ g: CIImage, _ from: Double, _ to: Double) -> CIImage {   // 0 at `from`, 1 at `to` (either direction), clamped
  let s = 1 / (to - from), b = -from * s
  return g.applyingFilter("CIColorMatrix", parameters: ["inputRVector": CIVector(x: s, y: 0, z: 0, w: 0), "inputGVector": CIVector(x: 0, y: s, z: 0, w: 0),
                                                        "inputBVector": CIVector(x: 0, y: 0, z: s, w: 0), "inputBiasVector": CIVector(x: b, y: b, z: b, w: 0)])
    .applyingFilter("CIColorClamp", parameters: ["inputMinComponents": CIVector(x: 0, y: 0, z: 0, w: 1), "inputMaxComponents": CIVector(x: 1, y: 1, z: 1, w: 1)])
}
func times(_ x: CIImage, _ y: CIImage) -> CIImage { x.applyingFilter("CIMultiplyCompositing", parameters: [kCIInputBackgroundImageKey: y]) }
func color(_ hex: String) -> CIColor {
  let v = UInt32(hex.dropFirst(), radix: 16) ?? 0x808080
  return CIColor(red: CGFloat((v >> 16) & 255) / 255, green: CGFloat((v >> 8) & 255) / 255, blue: CGFloat(v & 255) / 255)
}
func subjectMask(_ img: CIImage) -> CIImage {
  let e = img.extent, s = 1024 / max(e.width, e.height)
  let small = img.transformed(by: CGAffineTransform(translationX: -e.minX, y: -e.minY)).applyingFilter("CILanczosScaleTransform", parameters: [kCIInputScaleKey: s])
  let none = CIImage(color: .black).cropped(to: e)
  guard let cg = ctx.createCGImage(small, from: small.extent, format: .RGBA8, colorSpace: srgb) else { return none }
  let req = VNGenerateForegroundInstanceMaskRequest(), h = VNImageRequestHandler(cgImage: cg)
  guard (try? h.perform([req])) != nil, let r = req.results?.first,
        let buf = try? r.generateScaledMaskForImage(forInstances: r.allInstances, from: h) else { return none }
  let m = CIImage(cvPixelBuffer: buf).applyingFilter("CIMaximumComponent")
  return m.transformed(by: CGAffineTransform(scaleX: e.width / m.extent.width, y: e.height / m.extent.height))
    .transformed(by: CGAffineTransform(translationX: e.minX, y: e.minY)).applyingGaussianBlur(sigma: Double(e.width) / 500).cropped(to: e)
}
func mask(_ m: [String: Any], _ img: CIImage) -> CIImage {
  let e = img.extent
  func n(_ k: String, _ d: Double) -> Double { (m[k] as? NSNumber)?.doubleValue ?? d }
  func pt(_ k: String, _ d: [Double]) -> CIVector {
    let v = (m[k] as? [NSNumber])?.map { $0.doubleValue } ?? d
    return CIVector(x: e.minX + v[0] * e.width, y: e.minY + (1 - v[1]) * e.height)
  }
  var out = CIImage(color: .white)
  switch m["type"] as? String {
  case "linear":
    out = CIFilter(name: "CISmoothLinearGradient", parameters: ["inputPoint0": pt("from", [0.5, 0.5]), "inputPoint1": pt("to", [0.5, 0]),
                                                               "inputColor0": CIColor.black, "inputColor1": CIColor.white])!.outputImage!
  case "radial":
    let r = n("radius", 0.4) * Double(min(e.width, e.height))
    out = CIFilter(name: "CIRadialGradient", parameters: ["inputCenter": pt("center", [0.5, 0.5]), "inputRadius0": r * (1 - n("feather", 0.5)), "inputRadius1": r,
                                                         "inputColor0": CIColor.white, "inputColor1": CIColor.black])!.outputImage!
  case "subject": out = subjectMask(img)
  default: break
  }
  out = out.cropped(to: e)
  if m["min"] != nil || m["max"] != nil {
    let g = gray(img), f = n("feather", 0.1), lo = n("min", 0), hi = n("max", 1)
    out = times(out, times(ramp(g, lo - f, lo), ramp(g, hi + f, hi)))
  }
  return (m["invert"] as? Bool) == true ? out.applyingFilter("CIColorInvert") : out
}
func adjust(_ i: CIImage, _ s: [String: Any]) -> CIImage {
  func n(_ k: String) -> Double? { (s[k] as? NSNumber)?.doubleValue }
  let e = i.extent
  var o = i
  if let v = n("ev") { o = o.applyingFilter("CIExposureAdjust", parameters: [kCIInputEVKey: v]) }
  if n("highlights") != nil || n("shadows") != nil {
    o = o.applyingFilter("CIHighlightShadowAdjust", parameters: ["inputHighlightAmount": 1 + (n("highlights") ?? 0), "inputShadowAmount": n("shadows") ?? 0])
  }
  if n("warmth") != nil || n("tint") != nil {   // positive warmth = warmer, positive tint = more magenta
    o = o.applyingFilter("CITemperatureAndTint", parameters: ["inputNeutral": CIVector(x: 6500 + (n("warmth") ?? 0), y: n("tint") ?? 0), "inputTargetNeutral": CIVector(x: 6500, y: 0)])
  }
  if n("contrast") != nil || n("saturation") != nil {
    o = o.applyingFilter("CIColorControls", parameters: [kCIInputContrastKey: 1 + (n("contrast") ?? 0), kCIInputSaturationKey: 1 + (n("saturation") ?? 0)])
  }
  if let v = n("vibrance") { o = o.applyingFilter("CIVibrance", parameters: ["inputAmount": v]) }
  if let v = n("clarity") {
    // on display values and clamped: in linear light the overshoot goes negative per channel and dark edges turn blue
    o = o.applyingFilter("CILinearToSRGBToneCurve")
      .applyingFilter("CIUnsharpMask", parameters: [kCIInputRadiusKey: 0.012 * max(e.width, e.height), kCIInputIntensityKey: v])
      .applyingFilter("CIColorClamp", parameters: ["inputMinComponents": CIVector(x: 0, y: 0, z: 0, w: 0), "inputMaxComponents": CIVector(x: 1, y: 1, z: 1, w: 1)])
      .applyingFilter("CISRGBToneCurveToLinear")
  }
  if let c = (s["curve"] as? [[NSNumber]])?.map({ CIVector(x: $0[0].doubleValue, y: $0[1].doubleValue) }), c.count == 5 {
    // the curve is drawn for what the eye sees, so apply it on display values
    o = o.applyingFilter("CILinearToSRGBToneCurve")
      .applyingFilter("CIToneCurve", parameters: ["inputPoint0": c[0], "inputPoint1": c[1], "inputPoint2": c[2], "inputPoint3": c[3], "inputPoint4": c[4]])
      .applyingFilter("CISRGBToneCurveToLinear")
  }
  if let w = (s["bw"] as? [NSNumber])?.map({ $0.doubleValue }), w.count == 3 {
    let row = CIVector(x: w[0], y: w[1], z: w[2], w: 0)
    o = o.applyingFilter("CIColorMatrix", parameters: ["inputRVector": row, "inputGVector": row, "inputBVector": row])
  }
  for (key, from, to) in [("tone_shadows", 0.6, 0.05), ("tone_highlights", 0.4, 0.95)] {
    guard let hex = s[key] as? String else { continue }
    let toned = CIImage(color: color(hex)).cropped(to: e).applyingFilter("CISoftLightBlendMode", parameters: [kCIInputBackgroundImageKey: o])
    let k = n("tone_strength") ?? 0.35
    let m = ramp(gray(o), from, to).applyingFilter("CIColorMatrix", parameters: ["inputRVector": CIVector(x: k, y: 0, z: 0, w: 0), "inputGVector": CIVector(x: 0, y: k, z: 0, w: 0), "inputBVector": CIVector(x: 0, y: 0, z: k, w: 0)])
    o = toned.applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: o, kCIInputMaskImageKey: m])
  }
  if let v = n("vignette") {
    o = o.applyingFilter("CIVignetteEffect", parameters: [kCIInputCenterKey: CIVector(x: e.midX, y: e.midY), kCIInputRadiusKey: 0.85 * max(e.width, e.height) / 2, kCIInputIntensityKey: v, "inputFalloff": 0.6])
  }
  return o.cropped(to: e)
}

if a[safe: 3] == "auto" {
  // per-photo edits on top of the measured base, all optional:
  // {"ev": stops, "contrast": +-, "shadows": +-, "vibrance": +-, "saturation": +-, "warmth": kelvin, "rotate": degrees clockwise, "crop": [l,t,r,b]}
  let edits = (a[safe: 5].flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) } as? [String: Any]) ?? [:]
  func num(_ k: String) -> Double { (edits[k] as? NSNumber)?.doubleValue ?? 0 }
  // per scene: midtone target, exposure range, highlight cap (above 1 = ignore highlights), base shadow lift.
  // The cap looks at the 97th percentile, not the very top: a sun disc in frame is clipped at any exposure.
  let scenes: [String: (Double, Float, Float, Double, Double)] = [
    "daylight": (0.42, -2, 2.5, 0.96, 0), "overcast": (0.42, -2, 2.5, 0.96, 0), "golden_hour": (0.38, -2, 2, 0.96, 0.1),
    "backlit_sun": (0.33, -1.5, 1.5, 1.01, 0.3), "night": (0.24, -0.7, 0.7, 0.96, 0),
    "dark_subject": (0.50, -1, 2, 1.01, 0.4), "high_key": (0.58, -1, 2, 0.98, 0)]
  let (targetMedian, minEV, maxEV, highlightCap, baseShadow) = scenes[a[4]] ?? scenes["daylight"]!
  if raw.isLensCorrectionSupported { raw.isLensCorrectionEnabled = true }   // vignette and distortion
  raw.neutralTemperature += Float(num("warmth"))
  raw.scaleFactor = 0.1   // measure on a ~800px proxy
  // ponytail: one global exposure by bisection (median to target unless highlights hit the cap); anything the
  // scene table gets wrong is corrected per photo through the edits above.
  var lo = minEV, hi = maxEV
  for _ in 0..<8 {
    raw.exposure = (lo + hi) / 2
    let p = percentiles(raw.outputImage!, [0.5, 0.97])
    if p[0] < targetMedian && p[1] < highlightCap { lo = raw.exposure } else { hi = raw.exposure }
  }
  raw.exposure = lo
  let p = percentiles(raw.outputImage!, [0.01, 0.5, 0.97])
  // highlights stopped the exposure early (backlit scene): lift the shadows for the rest
  let shadow = max(-0.3, min(1, 0.2 + baseShadow + (targetMedian - p[1]) * 2.5 + num("shadows")))
  print(a[4], String(format: "exposure %+.2f EV  median %.2f  black %.2f  white %.2f  shadows %.2f", lo, p[1], p[0], p[2], shadow))
  raw.exposure = lo + Float(num("ev"))
  raw.scaleFactor = 1
  var img = raw.outputImage!
  func apply(_ name: String, _ params: [String: Any]) { img = img.applyingFilter(name, parameters: params) }
  apply("CIHighlightShadowAdjust", ["inputShadowAmount": shadow, "inputHighlightAmount": 0.85])
  apply("CIColorControls", [kCIInputContrastKey: 0.95 + num("contrast"), kCIInputSaturationKey: 1.0 + num("saturation")])
  apply("CIVibrance", ["inputAmount": 0.10 + num("vibrance")])
  // Apple's horizon straighten, without its tone "enhance" (that one blows backlit highlights); then the per-photo
  // rotation on top, so a correction made while looking at the result adds to what was already applied
  let geo = img.autoAdjustmentFilters(options: [.enhance: false, .redEye: false, .level: true, .crop: true])
  for f in geo { f.setValue(img, forKey: kCIInputImageKey); img = f.outputImage ?? img }
  if num("rotate") != 0 {
    // rotate about the centre (Core Image angles are counter-clockwise), then keep the largest same-shape rectangle inside
    let e = img.extent, t = -num("rotate") * .pi / 180, c = CGPoint(x: e.midX, y: e.midY)
    img = img.transformed(by: CGAffineTransform(translationX: c.x, y: c.y).rotated(by: t).translatedBy(x: -c.x, y: -c.y))
    let k = 1 / (cos(abs(t)) + max(e.width / e.height, e.height / e.width) * sin(abs(t)))
    img = img.cropped(to: CGRect(x: c.x - e.width * k / 2, y: c.y - e.height * k / 2, width: e.width * k, height: e.height * k))
  }
  if let c = (edits["crop"] as? [NSNumber])?.map({ $0.doubleValue }), c.count == 4, c[0] >= 0, c[1] >= 0, c[2] <= 1, c[3] <= 1,
     c[2] - c[0] > 0.2, c[3] - c[1] > 0.2 {
    let e = img.extent
    img = img.cropped(to: CGRect(x: e.minX + c[0] * e.width, y: e.minY + (1 - c[3]) * e.height, width: (c[2] - c[0]) * e.width, height: (c[3] - c[1]) * e.height))
  }
  if let f = edits["finish"] as? [String: Any] { img = adjust(img, f) }   // tint, highlights, clarity, vignette: after the crop, so a vignette sits on the final frame
  if let art = edits["art"] as? [String: Any], let name = art["name"] as? String, name.range(of: "^[a-z0-9_-]+$", options: .regularExpression) != nil {
    for s in (art["steps"] as? [[String: Any]]) ?? [] {
      let m = (s["mask"] as? [String: Any]).map { mask($0, img) }
      if (s["show"] as? Bool) == true, let m { img = m; break }
      let adj = adjust(img, s)
      img = m.map { adj.applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: img, kCIInputMaskImageKey: $0]) } ?? adj
    }
    try write(img, name)
    try write(img.applyingFilter("CILanczosScaleTransform", parameters: [kCIInputScaleKey: 1280 / max(img.extent.width, img.extent.height)]), name + ".view")
    exit(0)
  }
  try write(img, "fix")
  // small copy for the review app and for the model's second look
  try write(img.applyingFilter("CILanczosScaleTransform", parameters: [kCIInputScaleKey: 1280 / max(img.extent.width, img.extent.height)]), "view")
  exit(0)
}
try write(neutral, "neutral")
// the same auto-adjust chain Photos uses for its Enhance button; red-eye off (no flash portraits here)
var auto = neutral
let filters = neutral.autoAdjustmentFilters(options: [.redEye: false])
for f in filters { f.setValue(auto, forKey: kCIInputImageKey); auto = f.outputImage ?? auto }
print("auto filters:", filters.map { $0.name }.joined(separator: ", "))
try write(auto, "auto")

if a.count == 7, let ev = Float(a[3]), let boost = Float(a[4]), let dk = Float(a[5]), let hl = Float(a[6]) {
  // RAW-level changes recover highlights that a JPEG-level edit cannot
  raw.exposure = ev; raw.boostAmount = boost; raw.neutralTemperature += dk
  var look = raw.outputImage!
  let hs = CIFilter(name: "CIHighlightShadowAdjust", parameters: [kCIInputImageKey: look, "inputHighlightAmount": hl, "inputShadowAmount": 0.25])!
  look = hs.outputImage ?? look
  try write(look, "look")
}
