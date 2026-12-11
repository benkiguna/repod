import Foundation
import AVFoundation
import Testing
@testable import ITDBKit
@testable import RePodCore

/// The ALAC `AudioFiles.convert` writes, held to what an iPod 5G needs: the figures iTunes
/// writes in the magic cookie, the exact length and the index before the audio. Files that
/// lacked them (written by `AVAssetWriter`) were skipped on the first frame.
@Suite("Converting to Apple Lossless")
struct AudioConversionTests {

    /// 10 000 frames - not a multiple of the 4096-frame packet, so the last packet is short.
    static let frames = 10_000

    /// Interleaved stereo samples: a tone on the left, noise on the right. Noise does not
    /// compress, so the encoder has to store some frames whole, as in a loud master.
    static func samples(count: Int = frames) -> [Int16] {
        var state: UInt32 = 0x1234_5678
        var result: [Int16] = []
        result.reserveCapacity(count * 2)
        for frame in 0..<count {
            result.append(Int16(sin(Double(frame) * 0.05) * 20_000))
            state = state &* 1_664_525 &+ 1_013_904_223
            result.append(Int16(truncatingIfNeeded: state >> 16))
        }
        return result
    }

    /// A WAV file with the given 16-bit samples, or 24-bit ones made from them.
    static func wave(_ samples: [Int16], bitDepth: Int = 16, sampleRate: Int = 44_100) -> Data {
        let bytesPerSample = bitDepth / 8
        let dataSize = samples.count * bytesPerSample
        var data = Data()
        func u32(_ v: Int) { withUnsafeBytes(of: UInt32(v).littleEndian) { data.append(contentsOf: $0) } }
        func u16(_ v: Int) { withUnsafeBytes(of: UInt16(v).littleEndian) { data.append(contentsOf: $0) } }
        data.append(contentsOf: Array("RIFF".utf8)); u32(36 + dataSize); data.append(contentsOf: Array("WAVE".utf8))
        data.append(contentsOf: Array("fmt ".utf8)); u32(16); u16(1); u16(2); u32(sampleRate)
        u32(sampleRate * 2 * bytesPerSample); u16(2 * bytesPerSample); u16(bitDepth)
        data.append(contentsOf: Array("data".utf8)); u32(dataSize)
        for sample in samples {
            if bitDepth == 24 { data.append(0) }
            withUnsafeBytes(of: sample.littleEndian) { data.append(contentsOf: $0) }
        }
        return data
    }

    static func temporaryWave(_ data: Data) throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("repod-test-\(UUID().uuidString.prefix(8)).wav")
        try data.write(to: url)
        return url
    }

    /// Top-level boxes and a few inner ones of an M4A file - just what the iPod reads first.
    struct Boxes {
        let data: Data
        var top: [String] = []
        var cookie: (maxFrameBytes: UInt32, averageBitRate: UInt32)?
        /// (sample count, sample duration) runs of `stts`.
        var timeToSample: [(UInt32, UInt32)] = []

        init(_ data: Data) {
            self.data = data
            walk(0, data.count, top: true)
        }

        func u32(_ offset: Int) -> UInt32 {
            data[data.startIndex + offset..<data.startIndex + offset + 4].reduce(0) { $0 << 8 | UInt32($1) }
        }

        mutating func walk(_ start: Int, _ end: Int, top isTop: Bool, inSampleEntry: Bool = false) {
            var offset = start
            while offset + 8 <= end {
                let size = Int(u32(offset))
                let type = String(decoding: data[offset + 4..<offset + 8], as: UTF8.self)
                guard size >= 8, offset + size <= end else { return }
                if isTop { top.append(type) }
                switch type {
                case "moov", "trak", "mdia", "minf", "stbl": walk(offset + 8, offset + size, top: false)
                case "stsd": walk(offset + 16, offset + size, top: false)
                case "alac" where !inSampleEntry: walk(offset + 36, offset + size, top: false, inSampleEntry: true)
                case "alac":
                    // Full box (4) + frame length (4) + six bytes + max run (2), then max frame bytes and average bitrate.
                    cookie = (u32(offset + 12 + 4 + 8), u32(offset + 12 + 4 + 12))
                case "stts":
                    for run in 0..<Int(u32(offset + 12)) {
                        timeToSample.append((u32(offset + 16 + run * 8), u32(offset + 20 + run * 8)))
                    }
                default: break
                }
                offset += size
            }
        }
    }

    static func decoded(_ url: URL) throws -> [Int16] {
        let file = try AVAudioFile(forReading: url, commonFormat: .pcmFormatInt16, interleaved: true)
        let buffer = try #require(AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)))
        try file.read(into: buffer)
        let channels = Int(file.processingFormat.channelCount)
        let pointer = try #require(buffer.int16ChannelData)[0]
        return Array(UnsafeBufferPointer(start: pointer, count: Int(buffer.frameLength) * channels))
    }

    @Test("16-bit source: bit-exact, exact length, real cookie figures, index first")
    func losslessAtSourceRate() async throws {
        let source = Self.samples()
        let input = try Self.temporaryWave(Self.wave(source))
        defer { try? FileManager.default.removeItem(at: input) }
        let output = try await AudioFiles.convert(input, to: .appleLossless(sampleRate: 44_100))
        defer { try? FileManager.default.removeItem(at: output) }

        let stream = try #require(await AudioFiles.stream(at: output))
        #expect(stream.formatID == "alac")
        #expect(stream.bitsPerChannel == 16)
        #expect(stream.sampleRate == 44_100)
        #expect(AudioCompatibility.verdict(for: stream).isSupported)

        let boxes = Boxes(try Data(contentsOf: output))
        #expect(boxes.top.firstIndex(of: "moov")! < boxes.top.firstIndex(of: "mdat")!)
        let cookie = try #require(boxes.cookie)
        #expect(cookie.averageBitRate > 0)
        #expect(cookie.maxFrameBytes > 0 && cookie.maxFrameBytes < 40_961)
        // Two full packets and a short one - no padding, no empty packet.
        #expect(boxes.timeToSample.map(\.0) == [2, 1])
        #expect(boxes.timeToSample.map(\.1) == [4096, UInt32(Self.frames - 2 * 4096)])

        #expect(try Self.decoded(output) == source)
    }

    @Test("24-bit 96 kHz source: 16-bit 48 kHz, half the frames")
    func depthAndRateReduced() async throws {
        let input = try Self.temporaryWave(Self.wave(Self.samples(count: 96_000), bitDepth: 24, sampleRate: 96_000))
        defer { try? FileManager.default.removeItem(at: input) }
        let output = try await AudioFiles.convert(input, to: .appleLossless(sampleRate: 48_000))
        defer { try? FileManager.default.removeItem(at: output) }

        let stream = try #require(await AudioFiles.stream(at: output))
        #expect(stream.bitsPerChannel == 16)
        #expect(stream.sampleRate == 48_000)
        #expect(AudioCompatibility.verdict(for: stream).isSupported)
        let frames = Boxes(try Data(contentsOf: output)).timeToSample.reduce(0) { $0 + Int($1.0) * Int($1.1) }
        #expect(abs(frames - 48_000) <= 64)
    }

    @Test("tags are refused for Apple Lossless rather than dropped")
    func tagsRefused() async throws {
        let input = try Self.temporaryWave(Self.wave(Self.samples(count: 100)))
        defer { try? FileManager.default.removeItem(at: input) }
        await #expect(throws: AudioConversionError.self) {
            _ = try await AudioFiles.convert(input, to: .appleLossless(sampleRate: 44_100), tags: FileTags(title: "x"))
        }
    }
}
