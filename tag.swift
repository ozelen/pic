// tag in.jpg out.jpg "title" "kw1,kw2": writes title, caption and keywords into a copy without re-encoding the pixels.
// ponytail: ImageIO does this natively, so no exiftool dependency.
import Foundation
import ImageIO

let a = CommandLine.arguments
guard a.count == 5,
      let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: a[1]) as CFURL, nil),
      let type = CGImageSourceGetType(src),
      let dst = CGImageDestinationCreateWithURL(URL(fileURLWithPath: a[2]) as CFURL, type, 1, nil)
else { FileHandle.standardError.write("usage: tag in.jpg out.jpg title kw1,kw2\n".data(using: .utf8)!); exit(2) }
let meta = CGImageMetadataCreateMutable()
let iptc = kCGImagePropertyIPTCDictionary
CGImageMetadataSetValueMatchingImageProperty(meta, iptc, kCGImagePropertyIPTCObjectName, a[3] as CFString)
CGImageMetadataSetValueMatchingImageProperty(meta, iptc, kCGImagePropertyIPTCCaptionAbstract, a[3] as CFString)
CGImageMetadataSetValueMatchingImageProperty(meta, iptc, kCGImagePropertyIPTCKeywords, a[4].split(separator: ",").map(String.init) as CFArray)
let opts = [kCGImageDestinationMetadata: meta, kCGImageDestinationMergeMetadata: true] as CFDictionary
exit(CGImageDestinationCopyImageSource(dst, src, opts, nil) ? 0 : 1)
