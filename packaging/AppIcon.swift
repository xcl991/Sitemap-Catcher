import CoreGraphics
import Foundation
import ImageIO

// Draw the same sitemap symbol at each physical pixel size for the macOS icon set.
func render(size: Int) throws -> Data {
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    guard let canvas = CGContext(data: nil, width: size, height: size, bitsPerComponent: 8,
                                 bytesPerRow: size * 4, space: space,
                                 bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
        throw CocoaError(.fileWriteUnknown)
    }
    let scale = CGFloat(size) / 1024
    canvas.scaleBy(x: scale, y: scale)
    func color(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat) -> CGColor {
        CGColor(colorSpace: space, components: [r, g, b, 1])!
    }
    func rounded(_ rect: CGRect, _ radius: CGFloat) -> CGPath {
        CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
    }
    func node(_ x: CGFloat, _ y: CGFloat, _ width: CGFloat, _ height: CGFloat) {
        canvas.addPath(rounded(CGRect(x: x, y: y, width: width, height: height), width / 4))
        canvas.fillPath()
    }
    let tile = rounded(CGRect(x: 100, y: 100, width: 824, height: 824), 182)
    canvas.addPath(tile)
    canvas.clip()
    let background = CGGradient(colorsSpace: space,
                                colors: [color(0.09, 0.20, 0.40), color(0.08, 0.48, 0.49)] as CFArray,
                                locations: [0, 1])!
    canvas.drawLinearGradient(background, start: CGPoint(x: 200, y: 880),
                             end: CGPoint(x: 800, y: 160),
                             options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])

    let ink = color(0.87, 1, 0.97)
    canvas.setStrokeColor(ink)
    canvas.setLineWidth(27)
    canvas.setLineCap(.round)
    canvas.setLineJoin(.round)
    canvas.move(to: CGPoint(x: 512, y: 626))
    canvas.addLine(to: CGPoint(x: 512, y: 348))
    canvas.move(to: CGPoint(x: 324, y: 348))
    canvas.addLine(to: CGPoint(x: 324, y: 468))
    canvas.addLine(to: CGPoint(x: 700, y: 468))
    canvas.addLine(to: CGPoint(x: 700, y: 348))
    canvas.strokePath()
    canvas.setFillColor(ink)
    node(412, 575, 200, 149)
    for x in [CGFloat(324), 512, 700] {
        node(x - 56, 301, 112, 92)
    }
    canvas.setFillColor(color(0.11, 0.38, 0.46))
    node(454, 632, 116, 25)

    let encoded = NSMutableData()
    guard let image = canvas.makeImage(),
          let writer = CGImageDestinationCreateWithData(encoded, "public.png" as CFString, 1, nil)
    else { throw CocoaError(.fileWriteUnknown) }
    CGImageDestinationAddImage(writer, image, nil)
    guard CGImageDestinationFinalize(writer) else { throw CocoaError(.fileWriteUnknown) }
    return encoded as Data
}

// An ICNS element consists of a four-character type, a big-endian length
// including the 8-byte header, and the image. Each Retina slot has its own type.
func element(_ type: String, payload: Data) -> Data {
    var data = Data(type.utf8)
    var length = UInt32(payload.count + 8).bigEndian
    withUnsafeBytes(of: &length) { data.append(contentsOf: $0) }
    data.append(payload)
    return data
}

let slots = [("icp4", 16), ("ic11", 32), ("icp5", 32), ("ic12", 64),
             ("ic07", 128), ("ic13", 256), ("ic08", 256), ("ic14", 512),
             ("ic09", 512), ("ic10", 1024)]
var images = Data()
for (type, size) in slots {
    images.append(try element(type, payload: render(size: size)))
}
let output = URL(fileURLWithPath: CommandLine.arguments[1])
try element("icns", payload: images).write(to: output)
guard let source = CGImageSourceCreateWithURL(output as CFURL, nil),
      CGImageSourceGetCount(source) >= 7,
      CGImageSourceCreateImageAtIndex(source, 0, nil) != nil
else { throw CocoaError(.fileReadCorruptFile) }
