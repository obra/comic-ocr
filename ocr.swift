#!/usr/bin/swift

import Foundation
import Vision
import AppKit

// Usage: ocr.swift <image-directory> [output.json]

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: ocr.swift <image-directory> [output.json]\n", stderr)
    exit(1)
}

let stripDir = URL(fileURLWithPath: CommandLine.arguments[1])
let outputPath: URL
if CommandLine.arguments.count >= 3 {
    outputPath = URL(fileURLWithPath: CommandLine.arguments[2])
} else {
    outputPath = URL(fileURLWithPath: "transcripts.json")
}
let logPath = outputPath.deletingLastPathComponent().appendingPathComponent("ocr_progress.log")

func log(_ msg: String) {
    Swift.print(msg)
    let line = msg + "\n"
    if let data = line.data(using: .utf8) {
        if let fh = try? FileHandle(forWritingTo: logPath) {
            fh.seekToEndOfFile()
            fh.write(data)
            fh.closeFile()
        } else {
            try? data.write(to: logPath)
        }
    }
}

let fm = FileManager.default
let files = try fm.contentsOfDirectory(at: stripDir, includingPropertiesForKeys: nil)
    .filter { ["png", "gif", "jpg", "jpeg", "webp", "tiff", "bmp"].contains($0.pathExtension.lowercased()) }
    .sorted { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }

guard !files.isEmpty else {
    fputs("No image files found in \(stripDir.path)\n", stderr)
    exit(1)
}

log("Found \(files.count) images in \(stripDir.path)")

var results: [[String: Any]] = []
let semaphore = DispatchSemaphore(value: 0)

for (i, file) in files.enumerated() {
    guard let image = NSImage(contentsOf: file),
          let tiffData = image.tiffRepresentation,
          let bitmap = NSBitmapImageRep(data: tiffData),
          let cgImage = bitmap.cgImage else {
        log("[\(i+1)/\(files.count)] SKIP (can't load): \(file.lastPathComponent)")
        results.append([
            "filename": file.lastPathComponent,
            "text": "",
            "error": "Could not load image"
        ])
        continue
    }

    let request = VNRecognizeTextRequest { request, error in
        var entry: [String: Any] = ["filename": file.lastPathComponent]

        if let error = error {
            entry["text"] = ""
            entry["error"] = error.localizedDescription
        } else if let observations = request.results as? [VNRecognizedTextObservation] {
            let lines = observations.compactMap { $0.topCandidates(1).first?.string }
            entry["text"] = lines.joined(separator: "\n")
        } else {
            entry["text"] = ""
        }

        results.append(entry)
        log("[\(i+1)/\(files.count)] \(file.lastPathComponent)")
        semaphore.signal()
    }

    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
        semaphore.wait()
    } catch {
        log("[\(i+1)/\(files.count)] ERROR: \(file.lastPathComponent) - \(error)")
        results.append([
            "filename": file.lastPathComponent,
            "text": "",
            "error": error.localizedDescription
        ])
    }
}

let jsonArray = results.map { entry -> [String: String] in
    var clean: [String: String] = [:]
    clean["filename"] = entry["filename"] as? String ?? ""
    clean["text"] = entry["text"] as? String ?? ""
    if let err = entry["error"] as? String {
        clean["error"] = err
    }
    return clean
}

let jsonData = try JSONSerialization.data(withJSONObject: jsonArray, options: [.prettyPrinted, .sortedKeys])
try jsonData.write(to: outputPath)
log("\nDone! Wrote \(results.count) entries to \(outputPath.lastPathComponent)")
