import Foundation
import Vision
import ImageIO
import CoreGraphics

struct LabelOut: Codable {
    let name: String
    let confidence: Float
}

struct FrameOut: Codable {
    let path: String
    let labels: [LabelOut]
    let flat_ratio: Float
    let mean_luma: Float
    let std_luma: Float
    let green_ratio: Float
    let distance: Float?
}

struct Output: Codable {
    let ok: Bool
    let frames: [FrameOut]
    let error: String?
}

func loadImage(_ path: String) -> CGImage? {
    let url = URL(fileURLWithPath: path) as CFURL
    guard let source = CGImageSourceCreateWithURL(url, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(source, 0, nil)
}

func pixelMetrics(_ image: CGImage) -> (Float, Float, Float, Float) {
    let width = 64
    let height = 36
    var pixels = [UInt8](repeating: 0, count: width * height * 4)
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue
    return pixels.withUnsafeMutableBytes { buffer -> (Float, Float, Float, Float) in
        guard let base = buffer.baseAddress,
              let context = CGContext(
                data: base,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width * 4,
                space: colorSpace,
                bitmapInfo: bitmapInfo
              ) else {
            return (0, 0, 0, 0)
        }
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        let pixelBytes = buffer.bindMemory(to: UInt8.self)
        var luma = [Float](repeating: 0, count: width * height)
        var sum: Float = 0
        var green = 0
        for index in 0..<(width * height) {
            let r = Float(pixelBytes[index * 4])
            let g = Float(pixelBytes[index * 4 + 1])
            let b = Float(pixelBytes[index * 4 + 2])
            let value = 0.2126 * r + 0.7152 * g + 0.0722 * b
            luma[index] = value
            sum += value
            if g > r * 1.35 && g > b * 1.35 {
                green += 1
            }
        }
        let mean = sum / Float(width * height)
        var variance: Float = 0
        for value in luma {
            let diff = value - mean
            variance += diff * diff
        }
        let std = sqrt(variance / Float(width * height))
        var blocks = 0
        var flatBlocks = 0
        var blockY = 0
        while blockY + 8 <= height {
            var blockX = 0
            while blockX + 8 <= width {
                var blockSum: Float = 0
                var blockSumSq: Float = 0
                for y in blockY..<(blockY + 8) {
                    for x in blockX..<(blockX + 8) {
                        let value = luma[y * width + x]
                        blockSum += value
                        blockSumSq += value * value
                    }
                }
                let count = Float(64)
                let blockMean = blockSum / count
                let blockVar = max(0, blockSumSq / count - blockMean * blockMean)
                blocks += 1
                if blockVar < 18.0 {
                    flatBlocks += 1
                }
                blockX += 8
            }
            blockY += 8
        }
        return (
            blocks > 0 ? Float(flatBlocks) / Float(blocks) : 0,
            mean,
            std,
            Float(green) / Float(width * height)
        )
    }
}

func analyze(_ paths: [String]) -> Output {
    var frames: [FrameOut] = []
    var firstFeature: VNFeaturePrintObservation?
    for path in paths {
        guard let image = loadImage(path) else {
            return Output(ok: false, frames: frames, error: "cannot load image: \(path)")
        }
        let handler = VNImageRequestHandler(cgImage: image, options: [:])
        var labels: [LabelOut] = []
        if #available(macOS 13.0, *) {
            let classify = VNClassifyImageRequest()
            do {
                try handler.perform([classify])
                let observations = classify.results ?? []
                let sorted = observations.sorted { $0.confidence > $1.confidence }
                labels = sorted.prefix(10).map {
                    LabelOut(name: $0.identifier, confidence: $0.confidence)
                }
            } catch {
                labels = []
            }
        }
        let featureRequest = VNGenerateImageFeaturePrintRequest()
        var distance: Float? = nil
        do {
            try handler.perform([featureRequest])
            if let feature = featureRequest.results?.first as? VNFeaturePrintObservation {
                if let first = firstFeature {
                    var computed: Float = 0
                    try first.computeDistance(&computed, to: feature)
                    distance = computed
                } else {
                    firstFeature = feature
                    distance = 0
                }
            }
        } catch {
            distance = nil
        }
        let metrics = pixelMetrics(image)
        frames.append(
            FrameOut(
                path: path,
                labels: labels,
                flat_ratio: metrics.0,
                mean_luma: metrics.1,
                std_luma: metrics.2,
                green_ratio: metrics.3,
                distance: distance
            )
        )
    }
    return Output(ok: true, frames: frames, error: nil)
}

let arguments = Array(CommandLine.arguments.dropFirst())
guard arguments.first == "analyze" else {
    let output = Output(ok: false, frames: [], error: "usage: vision_helper analyze <frames...>")
    let data = try JSONEncoder().encode(output)
    FileHandle.standardOutput.write(data)
    exit(2)
}
let result = analyze(Array(arguments.dropFirst()))
do {
    let data = try JSONEncoder().encode(result)
    FileHandle.standardOutput.write(data)
    exit(result.ok ? 0 : 1)
} catch {
    let fallback = Output(ok: false, frames: [], error: "json encode failed")
    if let data = try? JSONEncoder().encode(fallback) {
        FileHandle.standardOutput.write(data)
    }
    exit(1)
}
