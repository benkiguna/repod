import Foundation
import AVFoundation
import AudioToolbox
import ITDBKit

/// Reading an audio file's parameters and converting it to a format the iPod plays.
/// The core knows only the rules (`AudioCompatibility`); here is everything that
/// needs AVFoundation.
public enum AudioFiles {

    /// Stream parameters from a file. `nil` when the file cannot be opened
    /// or has no audio track.
    public static func stream(at url: URL) async -> AudioStream? {
        let asset = AVURLAsset(url: url)
        guard let track = try? await asset.loadTracks(withMediaType: .audio).first,
              let description = try? await track.load(.formatDescriptions).first,
              let basic = CMAudioFormatDescriptionGetStreamBasicDescription(description)?.pointee
        else { return nil }
        let bitRate = (try? await track.load(.estimatedDataRate)).map { Int($0) } ?? 0
        return AudioStream(
            formatID: fourCharacterCode(basic.mFormatID),
            bitsPerChannel: Int(basic.mBitsPerChannel) > 0 ? Int(basic.mBitsPerChannel) : losslessBitDepth(basic),
            sampleRate: Int(basic.mSampleRate),
            channels: Int(basic.mChannelsPerFrame),
            bitRate: bitRate,
            fileExtension: url.pathExtension)
    }

    /// The verdict for a file on disk.
    public static func verdict(at url: URL) async -> AudioCompatibility.Verdict? {
        guard let stream = await stream(at: url) else { return nil }
        return AudioCompatibility.verdict(for: stream)
    }

    /// Transcodes a file to the format given by the verdict. Returns the URL of the
    /// resulting file in a temporary folder - the caller decides what to do with it.
    ///
    /// 16-bit ALAC is written by AudioToolbox (`appleLossless(_:to:sampleRate:progress:)`), AAC by
    /// `AVAssetWriter`. `tags` are written only to AAC; an ALAC conversion with tags is refused.
    public static func convert(_ url: URL, to target: AudioCompatibility.Target, tags: FileTags? = nil,
                               progress: (@Sendable (Double) -> Void)? = nil) async throws -> URL {
        let output = FileManager.default.temporaryDirectory
            .appendingPathComponent("repod-\(UUID().uuidString.prefix(8)).m4a")

        let settings: [String: Any]
        switch target {
        case .appleLossless(let rate):
            guard tags == nil else { throw AudioConversionError.tagsUnsupported(target) }
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, any Error>) in
                DispatchQueue.global(qos: .userInitiated).async {
                    do {
                        try appleLossless(url, to: output, sampleRate: rate, progress: progress)
                        continuation.resume()
                    } catch {
                        try? FileManager.default.removeItem(at: output)
                        continuation.resume(throwing: error)
                    }
                }
            }
            return output
        case .aac(let bitRate):
            settings = [
                AVFormatIDKey: kAudioFormatMPEG4AAC,
                AVSampleRateKey: 44_100,
                AVNumberOfChannelsKey: 2,
                AVEncoderBitRateKey: bitRate,
            ]
        }

        let asset = AVURLAsset(url: url)
        guard let source = try await asset.loadTracks(withMediaType: .audio).first else {
            throw AudioConversionError.noAudioTrack(url)
        }

        let writer = try AVAssetWriter(outputURL: output, fileType: .m4a)
        let input = AVAssetWriterInput(mediaType: .audio, outputSettings: settings)
        input.expectsMediaDataInRealTime = false
        guard writer.canAdd(input) else { throw AudioConversionError.cannotEncode(target) }
        writer.add(input)
        if let tags { writer.metadata = tags.metadataItems() }

        let reader = try AVAssetReader(asset: asset)
        // We decode to 16-bit PCM - that is the actual depth reduction,
        // the rest is just writing.
        let readerOutput = AVAssetReaderTrackOutput(track: source, outputSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false,
        ])
        guard reader.canAdd(readerOutput) else { throw AudioConversionError.cannotDecode(url.lastPathComponent) }
        reader.add(readerOutput)

        guard writer.startWriting() else { throw writer.error ?? AudioConversionError.cannotEncode(target) }
        writer.startSession(atSourceTime: .zero)
        guard reader.startReading() else { throw reader.error ?? AudioConversionError.cannotDecode(url.lastPathComponent) }

        let duration = (try? await asset.load(.duration).seconds) ?? 0
        let queue = DispatchQueue(label: "repod.convert")
        // AVAssetWriter and friends are not Sendable, and their whole life cycle is
        // here and runs on one queue - that is exactly what the box is for.
        let pipeline = ConversionPipeline(reader: reader, readerOutput: readerOutput, writer: writer, input: input)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, any Error>) in
            pipeline.run(on: queue, duration: duration, progress: progress) { result in
                switch result {
                case .success: continuation.resume()
                case .failure(let error): continuation.resume(throwing: error)
                }
            }
        }
        return output
    }

    /// 16-bit Apple Lossless through AudioToolbox, the encoder iTunes and `afconvert` use.
    ///
    /// Not `AVAssetWriter`: its ALAC plays everywhere on a Mac but an iPod 5G skips it on the
    /// first frame, counting it as played. Its magic cookie says average bitrate 0 and the
    /// largest possible frame (40961 bytes), its sample table has no short last frame (the
    /// end is padded with silence, plus an empty packet), and the index comes after the
    /// audio. 62 such files on one iPod had 2 plays between them (a skip counts as one), while
    /// 40% of its iTunes ALAC had been played. AudioToolbox writes the real figures, the exact length and the index first;
    /// the decoded samples are identical to the source's.
    static func appleLossless(_ url: URL, to output: URL, sampleRate: Int,
                              progress: (@Sendable (Double) -> Void)?) throws {
        var source: ExtAudioFileRef?
        try check(ExtAudioFileOpenURL(url as CFURL, &source), "open \(url.lastPathComponent)")
        guard let source else { throw AudioConversionError.cannotDecode(url.lastPathComponent) }
        defer { ExtAudioFileDispose(source) }

        var fileFormat = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        try check(ExtAudioFileGetProperty(source, kExtAudioFileProperty_FileDataFormat, &size, &fileFormat), "read the format")
        var sourceFrames: Int64 = 0
        size = UInt32(MemoryLayout<Int64>.size)
        try check(ExtAudioFileGetProperty(source, kExtAudioFileProperty_FileLengthFrames, &size, &sourceFrames), "read the length")
        let channels = UInt32(min(max(Int(fileFormat.mChannelsPerFrame), 1), 2))

        // The client side of both files: interleaved 16-bit integers at the target rate. Reading
        // into it is where the depth and the rate are reduced; writing from it is the encoding.
        var client = AudioStreamBasicDescription(
            mSampleRate: Double(sampleRate), mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked,
            mBytesPerPacket: 2 * channels, mFramesPerPacket: 1, mBytesPerFrame: 2 * channels,
            mChannelsPerFrame: channels, mBitsPerChannel: 16, mReserved: 0)
        let clientSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        try check(ExtAudioFileSetProperty(source, kExtAudioFileProperty_ClientDataFormat, clientSize, &client), "decode to 16-bit PCM")
        if Int(fileFormat.mSampleRate) != sampleRate { try bestRateConversion(source) }

        var alac = AudioStreamBasicDescription(
            mSampleRate: Double(sampleRate), mFormatID: kAudioFormatAppleLossless,
            mFormatFlags: kAppleLosslessFormatFlag_16BitSourceData, mBytesPerPacket: 0, mFramesPerPacket: 4096,
            mBytesPerFrame: 0, mChannelsPerFrame: channels, mBitsPerChannel: 0, mReserved: 0)
        var destination: ExtAudioFileRef?
        try check(ExtAudioFileCreateWithURL(output as CFURL, kAudioFileM4AType, &alac, nil,
                                            AudioFileFlags.eraseFile.rawValue, &destination), "create the M4A file")
        guard let destination else { throw AudioConversionError.cannotEncode(.appleLossless(sampleRate: sampleRate)) }
        var closed = false
        defer { if !closed { ExtAudioFileDispose(destination) } }
        try check(ExtAudioFileSetProperty(destination, kExtAudioFileProperty_ClientDataFormat, clientSize, &client), "encode from 16-bit PCM")

        let chunk: UInt32 = 32_768
        let byteCount = Int(chunk * client.mBytesPerFrame)
        let buffer = UnsafeMutableRawPointer.allocate(byteCount: byteCount, alignment: 16)
        defer { buffer.deallocate() }
        let expected = sourceFrames > 0 ? Double(sourceFrames) * Double(sampleRate) / fileFormat.mSampleRate : 0
        var written: Int64 = 0
        while true {
            var list = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(
                mNumberChannels: channels, mDataByteSize: UInt32(byteCount), mData: buffer))
            var frames = chunk
            try check(ExtAudioFileRead(source, &frames, &list), "decode \(url.lastPathComponent)")
            if frames == 0 { break }
            try check(ExtAudioFileWrite(destination, frames, &list), "encode Apple Lossless")
            written += Int64(frames)
            if let progress, expected > 0 { progress(min(1, Double(written) / expected)) }
        }
        guard written > 0 else { throw AudioConversionError.noAudioTrack(url) }
        // Disposing is what finishes the file: the sample table and the cookie are written then.
        closed = true
        try check(ExtAudioFileDispose(destination), "finish the M4A file")
    }

    /// The best sample rate converter for a read that changes the rate (96 -> 48 kHz).
    private static func bestRateConversion(_ file: ExtAudioFileRef) throws {
        var converter: AudioConverterRef?
        var size = UInt32(MemoryLayout<AudioConverterRef?>.size)
        try check(ExtAudioFileGetProperty(file, kExtAudioFileProperty_AudioConverter, &size, &converter), "find the converter")
        guard let converter else { return }
        var quality = kAudioConverterQuality_Max
        try check(AudioConverterSetProperty(converter, kAudioConverterSampleRateConverterQuality,
                                            UInt32(MemoryLayout<UInt32>.size), &quality), "set the converter quality")
        // A changed converter takes effect only after the configuration is set again.
        var none: UnsafeRawPointer? = nil
        try check(ExtAudioFileSetProperty(file, kExtAudioFileProperty_ConverterConfig,
                                          UInt32(MemoryLayout<UnsafeRawPointer?>.size), &none), "apply the converter quality")
    }

    private static func check(_ status: OSStatus, _ step: String) throws {
        guard status == noErr else { throw AudioConversionError.coreAudio(step: step, status: status) }
    }

    // MARK: - Helpers

    static func fourCharacterCode(_ value: AudioFormatID) -> String {
        let bytes = [UInt8((value >> 24) & 0xFF), UInt8((value >> 16) & 0xFF), UInt8((value >> 8) & 0xFF), UInt8(value & 0xFF)]
        return String(bytes: bytes, encoding: .ascii) ?? "\(value)"
    }

    /// ALAC does not fill `mBitsPerChannel`; the depth sits in `mFormatFlags`
    /// (1 = 16 bits, 2 = 20, 3 = 24, 4 = 32).
    static func losslessBitDepth(_ basic: AudioStreamBasicDescription) -> Int {
        guard basic.mFormatID == kAudioFormatAppleLossless else { return 0 }
        switch basic.mFormatFlags {
        case 1: return 16
        case 2: return 20
        case 3: return 24
        case 4: return 32
        default: return 0
        }
    }
}

/// A box for AVFoundation objects used only from one queue.
private final class ConversionPipeline: @unchecked Sendable {
    private let reader: AVAssetReader
    private let readerOutput: AVAssetReaderTrackOutput
    private let writer: AVAssetWriter
    private let input: AVAssetWriterInput

    init(reader: AVAssetReader, readerOutput: AVAssetReaderTrackOutput, writer: AVAssetWriter, input: AVAssetWriterInput) {
        self.reader = reader
        self.readerOutput = readerOutput
        self.writer = writer
        self.input = input
    }

    func run(on queue: DispatchQueue, duration: Double, progress: (@Sendable (Double) -> Void)?,
             completion: @escaping @Sendable (Result<Void, any Error>) -> Void) {
        input.requestMediaDataWhenReady(on: queue) { [self] in
            while input.isReadyForMoreMediaData {
                guard reader.status == .reading, let buffer = readerOutput.copyNextSampleBuffer() else {
                    input.markAsFinished()
                    if reader.status == .failed {
                        completion(.failure(reader.error ?? AudioConversionError.cannotDecode(reader.asset.description)))
                    } else {
                        writer.finishWriting { [self] in
                            if writer.status == .completed { completion(.success(())) }
                            else { completion(.failure(writer.error ?? AudioConversionError.writerFailed)) }
                        }
                    }
                    return
                }
                if let progress, duration > 0 {
                    let seconds = CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(buffer))
                    progress(min(1, max(0, seconds / duration)))
                }
                input.append(buffer)
            }
        }
    }
}

public enum AudioConversionError: Error, CustomStringConvertible {
    case noAudioTrack(URL)
    case cannotDecode(String)
    case cannotEncode(AudioCompatibility.Target)
    case writerFailed
    case tagsUnsupported(AudioCompatibility.Target)
    case coreAudio(step: String, status: OSStatus)

    public var description: String {
        switch self {
        case .noAudioTrack(let url): "no audio track in \(url.lastPathComponent)"
        case .cannotDecode(let what): "cannot decode \(what)"
        case .cannotEncode(let target): "cannot encode to \(target.label)"
        case .writerFailed: "asset writer failed"
        case .tagsUnsupported(let target): "tags cannot be written during conversion to \(target.label)"
        case .coreAudio(let step, let status): "cannot \(step) (Core Audio error \(status))"
        }
    }
}
