// Offline OCR helper for the standalone story skipper (macOS Vision).
// Build: swiftc -O scripts/vision_screen_ocr.swift -o tools/apple-vision-ocr/vision-ocr
import Foundation
import Vision
import ImageIO

func fail(_ text: String) -> Never {
    FileHandle.standardError.write(Data((text + "\n").utf8))
    exit(1)
}

guard CommandLine.arguments.count == 2 else { fail("Usage: vision-ocr image.png") }
let url = URL(fileURLWithPath: CommandLine.arguments[1])
guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else { fail("Cannot open image") }
let width = image.width, height = image.height
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.usesLanguageCorrection = false
request.minimumTextHeight = 0.008
request.customWords = ["跳过", "跳过剧情", "跳过动画", "是否跳过剧情", "确定", "确认", "取消"]
do {
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    let rows: [[String: Any]] = (request.results ?? []).compactMap { observation in
        guard let candidate = observation.topCandidates(1).first else { return nil }
        let box = observation.boundingBox
        return ["text": candidate.string, "confidence": candidate.confidence,
                "x": box.minX * Double(width),
                "y": (1.0 - box.maxY) * Double(height),
                "width": box.width * Double(width), "height": box.height * Double(height)]
    }
    let data = try JSONSerialization.data(withJSONObject: ["width": width, "height": height, "items": rows], options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([10]))
} catch { fail("Vision OCR failed: \(error)") }
