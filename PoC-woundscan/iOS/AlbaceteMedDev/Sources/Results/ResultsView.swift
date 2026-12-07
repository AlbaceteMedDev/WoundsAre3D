// ResultsView.swift
// AlbaceteMedDev

import SwiftUI

struct ResultsView: View {

    let scanId: String
    let scanNumber: Int
    let onDismiss: (() -> Void)?
    @StateObject private var viewModel: ResultsViewModel

    init(scanId: String, scanNumber: Int = 0, onDismiss: (() -> Void)? = nil) {
        self.scanId = scanId
        self.scanNumber = scanNumber
        self.onDismiss = onDismiss
        _viewModel = StateObject(wrappedValue: ResultsViewModel(scanId: scanId))
    }

    var body: some View {
        Group {
            switch viewModel.state {
            case .polling:
                pollingView
            case .loading:
                loadingView
            case .loaded(let results):
                resultsScrollView(results)
            case .failed(let message):
                errorView(message)
            }
        }
        .onAppear { viewModel.start() }
    }

    // MARK: - States

    private var pollingView: some View {
        VStack(spacing: 20) {
            ProgressView().progressViewStyle(.circular).scaleEffect(1.4)
            Text("Processing scan…").font(.headline)
            Text("Attempt \(viewModel.pollAttempt) of \(AppConstants.Polling.maxAttempts)")
                .font(.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemGroupedBackground).ignoresSafeArea())
    }

    private var loadingView: some View {
        VStack(spacing: 16) {
            ProgressView().progressViewStyle(.circular).scaleEffect(1.4)
            Text("Loading results…").font(.headline)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemGroupedBackground).ignoresSafeArea())
    }

    private func errorView(_ message: String) -> some View {
        VStack(spacing: 20) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 48)).foregroundStyle(.orange)
            Text("Something went wrong").font(.title3.bold())
            Text(message).font(.subheadline).foregroundStyle(.secondary)
                .multilineTextAlignment(.center).padding(.horizontal, 32)
            Button("Go Back") { onDismiss?() }
                .font(.subheadline.bold())
                .padding(.horizontal, 24).padding(.vertical, 10)
                .background(.blue, in: Capsule())
                .foregroundStyle(.white)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemGroupedBackground).ignoresSafeArea())
    }

    private func resultsScrollView(_ results: ScanResultsResponse) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 24) {

                // Header
                HStack(alignment: .center) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Scan Results")
                            .font(.title2.bold())
                        Text(scanNumber > 0 ? "Scan #\(scanNumber)" : "Scan \(scanId.prefix(8))…")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button(action: { onDismiss?() }) {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 28))
                            .foregroundStyle(.secondary)
                    }
                }
                .padding(.horizontal)
                .padding(.top, 8)

                sectionHeader("Measurements")
                LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 12) {
                    MeasurementCard.length(results.measurements.lengthMm)
                    MeasurementCard.width(results.measurements.widthMm)
                    MeasurementCard.bedArea(results.measurements.bedAreaCm2)
                    MeasurementCard.depth(results.measurements.depthMm)
                    MeasurementCard.periWoundArea(results.measurements.periWoundAreaCm2)
                    if let volume = results.measurements.volumeMl {
                        MeasurementCard.volume(volume, confidence: results.measurements.volumeEstimate?.confidence)
                    }
                }
                .padding(.horizontal)

                sectionHeader("Top View Diagram")
                AsyncSVGView(urlString: results.diagrams.diagramTop)
                    .frame(maxWidth: .infinity)
                    .frame(height: UIScreen.main.bounds.width - 32)
                    .clipShape(RoundedRectangle(cornerRadius: 12))
                    .padding(.horizontal)

                sectionHeader("Cross-Section Diagram")
                AsyncImageView(urlString: results.diagrams.diagramCross)
                    .frame(maxWidth: .infinity).frame(height: 200)
                    .clipShape(RoundedRectangle(cornerRadius: 12))
                    .padding(.horizontal)

                sectionHeader("Measurement Summary")
                Text(results.narration.trimmingCharacters(in: .whitespacesAndNewlines))
                    .font(.body).foregroundStyle(.primary).lineSpacing(4)
                    .padding(16).frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color(.secondarySystemGroupedBackground))
                    .clipShape(RoundedRectangle(cornerRadius: 12))
                    .padding(.horizontal)

                disclaimerView

                Spacer(minLength: 32)
            }
            .frame(maxWidth: .infinity)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(.systemGroupedBackground).ignoresSafeArea())
    }

    private func sectionHeader(_ title: String) -> some View {
        Text(title).font(.headline).padding(.horizontal)
    }

    private var disclaimerView: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: "info.circle")
                .foregroundStyle(.secondary).font(.footnote).padding(.top, 1)
            Text("These measurements are generated from LiDAR sensor data for informational purposes only. They do not constitute a clinical assessment, medical diagnosis, or treatment recommendation.")
                .font(.footnote).foregroundStyle(.secondary).lineSpacing(3)
        }
        .padding(14).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(.secondarySystemGroupedBackground))
        .clipShape(RoundedRectangle(cornerRadius: 12))
        .padding(.horizontal)
    }
}

// MARK: - AsyncSVGView

import WebKit

struct AsyncSVGView: UIViewRepresentable {
    let urlString: String

    func makeUIView(context: Context) -> WKWebView {
        let webView = WKWebView()
        webView.scrollView.isScrollEnabled = false
        webView.scrollView.bouncesZoom = false
        webView.isOpaque = false
        webView.backgroundColor = .clear
        webView.scrollView.backgroundColor = .clear
        webView.navigationDelegate = context.coordinator
        webView.setContentHuggingPriority(.defaultLow, for: .horizontal)
        webView.setContentHuggingPriority(.defaultLow, for: .vertical)
        webView.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        webView.setContentCompressionResistancePriority(.defaultLow, for: .vertical)
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        guard let url = URL(string: urlString) else { return }
        webView.load(URLRequest(url: url))
    }

    func sizeThatFits(_ proposal: ProposedViewSize, uiView: WKWebView, context: Context) -> CGSize? {
        proposal.replacingUnspecifiedDimensions()
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    class Coordinator: NSObject, WKNavigationDelegate {
        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            let js = """
                (function() {
                    var svg = document.querySelector('svg');
                    if (!svg) return;
                    svg.removeAttribute('width');
                    svg.removeAttribute('height');
                    svg.style.width  = '100%';
                    svg.style.height = '100%';
                    svg.style.display = 'block';
                    var s = document.documentElement.style;
                    s.height = '100%'; s.margin = '0'; s.padding = '0';
                    var b = document.body.style;
                    b.height = '100%'; b.margin = '0'; b.padding = '0';
                    b.display = 'flex';
                    b.alignItems = 'center';
                    b.justifyContent = 'center';
                    b.backgroundColor = 'transparent';
                })();
            """
            webView.evaluateJavaScript(js, completionHandler: nil)
        }
    }
}

// MARK: - AsyncImageView

struct AsyncImageView: View {
    let urlString: String
    var body: some View {
        AsyncImage(url: URL(string: urlString)) { phase in
            switch phase {
            case .empty:
                ProgressView()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .background(Color(.secondarySystemGroupedBackground))
            case .success(let image):
                image.resizable().scaledToFit()
                    .frame(maxWidth: .infinity)
            case .failure:
                VStack(spacing: 8) {
                    Image(systemName: "photo.badge.exclamationmark")
                        .font(.system(size: 32)).foregroundStyle(.secondary)
                    Text("Failed to load diagram").font(.caption).foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Color(.secondarySystemGroupedBackground))
            @unknown default:
                EmptyView()
            }
        }
    }
}

#Preview {
    ResultsView(scanId: "6e5cb8b3-94b6-4bad-be07-8e17339f07ef")
}

// MARK: - Measurement cards preview (no network required)

#Preview("Measurements with Volume") {
    ScrollView {
        VStack(alignment: .leading, spacing: 24) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Scan Results").font(.title2.bold())
                Text("Scan #3").font(.caption).foregroundStyle(.secondary)
            }
            .padding(.horizontal)
            .padding(.top, 8)

            Text("Measurements").font(.headline).padding(.horizontal)

            LazyVGrid(columns: [GridItem(.flexible()), GridItem(.flexible())], spacing: 12) {
                MeasurementCard.length(42.3)
                MeasurementCard.width(28.7)
                MeasurementCard.bedArea(9.84)
                MeasurementCard.depth(6.2)
                MeasurementCard.periWoundArea(31.42)
                MeasurementCard.volume(0.48, confidence: "low")
            }
            .padding(.horizontal)
        }
        .padding(.bottom, 32)
    }
    .background(Color(.systemGroupedBackground).ignoresSafeArea())
}
