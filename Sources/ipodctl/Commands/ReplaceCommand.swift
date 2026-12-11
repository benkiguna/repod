import Foundation
import ITDBKit
import RePodCore

/// `replace MANIFEST.json [--apply]` - a new file for songs already on the iPod, in one write.
///
///     { "version": 1,
///       "songs": [ { "id": 3554, "file": "~/Music/Album/02 - Song.flac" } ] }
///
/// The record stays: its id, plays, rating, artwork and playlists. Only the file and what
/// describes it (path, size, length, bitrate, kind) change. A file the iPod would not play goes
/// in converted. The given file is only read; the song's current file on the iPod goes away
/// after the database is written. A file whose length is more than 2 s away from the song's
/// is refused - that is a different recording, or the wrong song.
enum ReplaceCommand {
    struct Manifest: Decodable {
        let version: Int
        let songs: [Song]
        struct Song: Decodable {
            let id: UInt32
            let file: String
        }
    }

    static let lengthTolerance: UInt32 = 2_000

    static func run(_ call: Invocation) async throws {
        guard let path = call.positional(valueFlags: []).first else { throw CommandError("give the manifest file") }
        let url = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
        let manifest: Manifest
        do {
            manifest = try JSONDecoder().decode(Manifest.self, from: Data(contentsOf: url))
        } catch {
            throw CommandError("cannot read the manifest \(url.path): \(error)")
        }
        guard manifest.version == 1 else { throw CommandError("manifest version \(manifest.version) is not supported (1 is)") }

        let device = try openDevice(call)
        let onDevice = try DeviceLibrary(reading: device, for: call)
        let library = onDevice.library
        let capabilities = IPodCapabilities.resolve(for: device)
        let byID = Dictionary(library.tracks.map { ($0.uniqueID, $0) }, uniquingKeysWith: { first, _ in first })

        var changes = ChangeSet()
        var queued: Set<UInt32> = []
        var lines: [String] = [], skipped: [String] = []
        for song in manifest.songs {
            guard let track = byID[song.id] else { skipped.append("song \(song.id): not on the iPod"); continue }
            guard !queued.contains(song.id) else { skipped.append("song \(song.id): listed twice"); continue }
            let source = URL(fileURLWithPath: (song.file as NSString).expandingTildeInPath)
            let job: PendingFileImport
            do {
                job = try await PendingFileImport.replacement(for: track, with: source, on: device.paths, capabilities: capabilities)
            } catch {
                skipped.append("\(track.title ?? "?") (\(song.id)): \(error)"); continue
            }
            let gap = max(job.durationMilliseconds, track.durationMilliseconds) - min(job.durationMilliseconds, track.durationMilliseconds)
            guard job.durationMilliseconds > 0, gap <= lengthTolerance else {
                skipped.append("\(track.title ?? "?") (\(song.id)): \(source.lastPathComponent) is \(seconds(job.durationMilliseconds)), "
                               + "the song is \(seconds(track.durationMilliseconds))")
                continue
            }
            changes.queueFileImport(job)
            queued.insert(song.id)
            let conversion = job.target.map { " -> \($0.label)" } ?? ""
            lines.append("\(track.album ?? "?") / \(track.title ?? "?"): \(source.lastPathComponent) (\(job.formatLabel)\(conversion))")
        }

        report("Replace files", [
            ("iPod", "\(device.volume.name) - \(device.model.name)"),
            ("songs to replace", "\(queued.count)"),
            ("converting", "\(changes.fileImports.values.filter(\.needsConversion).count)"),
            ("skipped", "\(skipped.count)"),
            ("writing", device.supportsWriting ? "allowed" : "BLOCKED: \(device.readOnlyReason?.description ?? "?")"),
        ])
        for line in lines.prefix(80) { print("  + \(line)") }
        if lines.count > 80 { print("  ... and \(lines.count - 80) more") }
        for line in skipped { print("  - SKIPPED \(line)") }
        guard !queued.isEmpty else { print("\n  Nothing to write."); return }
        guard call.has("--apply") else { print("\n  That was a preview. To write: add --apply"); return }

        print("")
        announce(try await onDevice.write(library, changes: changes, note: "ipodctl replace (\(queued.count) songs)"))
    }

    static func seconds(_ milliseconds: UInt32) -> String { String(format: "%.1f s", Double(milliseconds) / 1000) }
}
