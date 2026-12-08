// CaptureViewModel.swift
// AlbaceteMedDev
//
// State machine for the capture screen.
// States: idle → scanning → uploading → processing → done / failed

import Combine
import Foundation
import SwiftUI

// MARK: - Capture State

enum CaptureState: Equatable {
    case idle
    case scanning(framesCaptured: Int)   // 0-5 frames captured (burst mode)
    case sweeping(progress: Double, tooFast: Bool)   // sweep mode: fraction of the target travel
    case uploading(progress: Double)     // 0.0 - 1.0
    case processing                      // Waiting for pipeline to complete
    case done(scanId: String)            // Ready to show results
    case failed(String)                  // Error message

    var isActionable: Bool {
        self == .idle
    }

    var statusMessage: String {
        switch self {
        case .idle:
            if AppConstants.Capture.mode == .sweep {
                let cm = Int(AppConstants.Capture.sweepTargetMeters * 100)
                return "Centre the wound in the circle and tap Scan, then slowly slide the phone about \(cm) cm sideways, keeping the wound in the circle."
            }
            return "Centre the wound in the circle and tap Scan."
        case .scanning(let count):
            return "Hold still — capturing frame \(max(1, count)) of \(AppConstants.Capture.frameCount)…"
        case .sweeping(let progress, let tooFast):
            if tooFast { return "Slower — slide the phone smoothly" }
            return progress < 0.05
                ? "Now slide the phone slowly sideways ↔"
                : "Keep sliding, wound in the circle… \(Int(progress * 100))%"
        case .uploading(let progress):
            let pct = Int(progress * 100)
            return "Uploading… \(pct)%"
        case .processing:
            return "Processing scan…"
        case .done:
            return "Scan complete."
        case .failed(let message):
            return "Scan failed: \(message)"
        }
    }
}

// MARK: - CaptureViewModel

@MainActor
final class CaptureViewModel: ObservableObject {

    // MARK: Published State

    @Published private(set) var captureState: CaptureState = .idle
    @Published private(set) var completedScanId: String?
    @Published private(set) var guidance = CaptureGuidance()
    @Published private(set) var completedScanNumber: Int = 0

    /// Operator label stored with the scan (e.g. "W5 25cm matte"). Cleared after each scan.
    @Published var label: String = ""

    // MARK: Private

    private static let scanCountKey = "totalScanCount"
    private static let maxConcurrentUploads = 6

    // MARK: Dependencies

    let captureSession = ARLiDARCaptureSession()
    private let apiClient = ScanAPIClient()
    private var cancellables = Set<AnyCancellable>()

    init() {
        captureSession.$guidance
            .receive(on: DispatchQueue.main)
            .assign(to: &$guidance)
    }

    /// Scan is allowed when idle and, if guidance is enforced, no blocking check fails
    /// (distance, tracking, depth). Tilt, motion and light only warn.
    var canScan: Bool {
        captureState.isActionable && (!AppConstants.Guidance.enforce || guidance.canScan)
    }

    // MARK: - Public Actions

    /// Starts the ARKit session and observes any session-level errors.
    func startSession() {
        // Forward any session error (e.g. LiDAR not supported) to captureState
        // so the user sees a clear message instead of a silent black screen.
        captureSession.$error
            .compactMap { $0 }
            .sink { [weak self] error in
                guard let self, case .idle = self.captureState else { return }
                self.captureState = .failed(error.localizedDescription)
            }
            .store(in: &cancellables)

        captureSession.start()
    }

    /// Stops the ARKit session.
    func stopSession() {
        captureSession.stop()
        cancellables.removeAll()
    }

    /// Main scan action: capture → upload → poll until complete.
    func startScan() {
        guard canScan else { return }

        Task {
            await runScanPipeline()
        }
    }

    /// Resets to idle so the user can scan again. Label is cleared for a fresh start.
    func reset() {
        captureState = .idle
        completedScanId = nil
        completedScanNumber = 0
        label = ""
    }

    // MARK: - Scan Counter

    /// Increments and persists the global scan count, returning the new number.
    private static func nextScanNumber() -> Int {
        let next = UserDefaults.standard.integer(forKey: scanCountKey) + 1
        UserDefaults.standard.set(next, forKey: scanCountKey)
        return next
    }

    // MARK: - Private Pipeline

    private func runScanPipeline() async {
        let trimmedLabel = label.trimmingCharacters(in: .whitespacesAndNewlines)
        let scanLabel: String? = trimmedLabel.isEmpty ? nil : trimmedLabel
        let guidanceAtPress = guidance

        do {
            // Step 1 — Capture: a sideways sweep (multi-view depth) or a burst of 5 frames
            let mode = AppConstants.Capture.mode
            let frames: [CapturedFrame]
            switch mode {
            case .sweep:
                captureState = .sweeping(progress: 0, tooFast: false)
                frames = try await captureSession.captureSweep(label: scanLabel) { [weak self] p in
                    self?.captureState = .sweeping(progress: p.fraction, tooFast: p.tooFast)
                }
                // Ensure 100% is shown before transitioning to uploading.
                // The sweep may exit via timeout with the last reported value below 100%,
                // and without a yield SwiftUI would never render the final progress value.
                captureState = .sweeping(progress: 1.0, tooFast: false)
                try await Task.sleep(nanoseconds: 400_000_000) // 0.4 s — visible but not annoying
            case .burst:
                captureState = .scanning(framesCaptured: 0)
                frames = try await captureSession.captureBurst(label: scanLabel) { [weak self] count in
                    self?.captureState = .scanning(framesCaptured: count)
                }
            }

            // Step 2 — Create scan on backend, get presigned URLs (5 per frame)
            captureState = .uploading(progress: 0.0)
            let sessionPayload = buildSessionPayload(label: scanLabel, guidance: guidanceAtPress,
                                                     mode: mode, frameCount: frames.count)
            let scanResponse = try await apiClient.createScan(sessionPayload: sessionPayload)

            // Step 3 — Upload all 25 files via presigned PUT URLs
            try await uploadFrames(frames, uploadUrls: scanResponse.uploadUrls)

            // Step 4 — Poll status until COMPLETE or FAILED
            captureState = .processing
            try await pollUntilComplete(scanId: scanResponse.scanId)

            // Step 5 — Done
            let scanNumber = Self.nextScanNumber()
            completedScanNumber = scanNumber
            completedScanId = scanResponse.scanId
            captureState = .done(scanId: scanResponse.scanId)

        } catch {
            captureState = .failed(error.localizedDescription)
        }
    }

    // MARK: - Upload

    private struct UploadJob: Sendable {
        let filename: String
        let data: Data
        let contentType: String
        let url: URL
    }

    /// Uploads every file, a few at a time, updating progress as each one finishes.
    private func uploadFrames(_ frames: [CapturedFrame], uploadUrls: [String: String]) async throws {
        var jobs: [UploadJob] = []
        for frame in frames {
            for (filename, data, contentType) in try buildUploadFiles(for: frame) {
                guard let urlString = uploadUrls[filename], let url = URL(string: urlString) else {
                    throw ScanAPIError.uploadFailed(filename)
                }
                jobs.append(UploadJob(filename: filename, data: data, contentType: contentType, url: url))
            }
        }

        let client = apiClient
        let total = jobs.count
        var finished = 0
        var pending = jobs.makeIterator()

        try await withThrowingTaskGroup(of: Void.self) { group in
            for _ in 0..<min(Self.maxConcurrentUploads, total) {
                if let job = pending.next() {
                    group.addTask { try await client.uploadFile(data: job.data, to: job.url, contentType: job.contentType) }
                }
            }
            while try await group.next() != nil {
                finished += 1
                captureState = .uploading(progress: Double(finished) / Double(total))
                if let job = pending.next() {
                    group.addTask { try await client.uploadFile(data: job.data, to: job.url, contentType: job.contentType) }
                }
            }
        }
    }

    /// Builds the (filename, data, contentType) tuples for a single frame.
    private func buildUploadFiles(for frame: CapturedFrame) throws -> [(String, Data, String)] {
        var files: [(String, Data, String)] = []
        let i = frame.index

        // RGB JPEG (encoded at capture time)
        files.append(("frame_\(i)_rgb.jpg", frame.rgbJPEG, "image/jpeg"))

        // Depth binary
        files.append(("frame_\(i)_depth.bin", frame.depthData, "application/octet-stream"))

        // Confidence binary
        files.append(("frame_\(i)_confidence.bin", frame.confidenceData, "application/octet-stream"))

        // Intrinsics JSON
        let intrinsicsData = try JSONEncoder().encode(frame.intrinsics)
        files.append(("frame_\(i)_intrinsics.json", intrinsicsData, "application/json"))

        // Metadata JSON
        let metadataData = try JSONEncoder().encode(frame.metadata)
        files.append(("frame_\(i)_metadata.json", metadataData, "application/json"))

        return files
    }

    // MARK: - Polling

    private func pollUntilComplete(scanId: String) async throws {
        for attempt in 0..<AppConstants.Polling.maxAttempts {
            let statusResponse = try await apiClient.getScanStatus(scanId: scanId)

            switch statusResponse.status {
            case .complete:
                return
            case .failed:
                throw PipelineError.processingFailed(reason: statusResponse.error)
            case .uploading, .processing:
                // Still running — wait and retry
                if attempt < AppConstants.Polling.maxAttempts - 1 {
                    try await Task.sleep(
                        nanoseconds: UInt64(AppConstants.Polling.intervalSeconds * 1_000_000_000)
                    )
                }
            }
        }
        throw PipelineError.timeout
    }

    // MARK: - Session Payload

    /// Stored as-is in DynamoDB by POST /scans, so only strings, integers and booleans
    /// (DynamoDB rejects JSON floats there). Full numeric detail is in each frame's metadata.json.
    /// `frameCount` tells POST /scans how many frames to issue upload URLs for (5 files each).
    private func buildSessionPayload(label: String?, guidance: CaptureGuidance,
                                     mode: AppConstants.Capture.Mode, frameCount: Int) -> [String: Any] {
        let formatter = ISO8601DateFormatter()
        let interval = mode == .sweep ? AppConstants.Capture.sweepFrameIntervalSeconds
                                      : AppConstants.Capture.frameIntervalSeconds
        var payload: [String: Any] = [
            "capturedAt": formatter.string(from: Date()),
            "captureMode": mode.rawValue,
            "frameCount": frameCount,
            "frameIntervalMs": Int(interval * 1000),
            "appVersion": DeviceInfo.appVersion,
            "appBuild": DeviceInfo.appBuild,
            "deviceModel": DeviceInfo.model,
            "systemVersion": DeviceInfo.systemVersion,
            "guidanceEnforced": AppConstants.Guidance.enforce,
            "captureGuidance": guidance.summary
        ]
        if let label {
            payload["label"] = label
        }
        return payload
    }
}

// MARK: - Pipeline Errors

enum PipelineError: LocalizedError {
    case processingFailed(reason: String?)
    case timeout

    var errorDescription: String? {
        switch self {
        case .processingFailed(let reason):
            if let reason, !reason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return reason
            }
            return "Scan processing failed on the server."
        case .timeout:
            return "Processing is taking longer than expected. Please try again."
        }
    }
}
