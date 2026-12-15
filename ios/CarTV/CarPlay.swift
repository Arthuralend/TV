import AVFoundation
import CarPlay
import Combine
import MediaPlayer
import UIKit

/// CarPlay scene (Car IPTV Player only). Declared in Info.plist under CPTemplateApplicationSceneSessionRoleApplication.
final class CarPlaySceneDelegate: UIResponder, CPTemplateApplicationSceneDelegate {
    func templateApplicationScene(_ templateApplicationScene: CPTemplateApplicationScene,
                                  didConnect interfaceController: CPInterfaceController) {
        CarPlayController.shared.connect(interfaceController)
    }

    func templateApplicationScene(_ templateApplicationScene: CPTemplateApplicationScene,
                                  didDisconnectInterfaceController interfaceController: CPInterfaceController) {
        CarPlayController.shared.disconnect()
    }
}

/// Channel lists on the car's screen and playback through the system player.
/// With the CarPlay Video entitlement the car shows the picture while parked;
/// whenever the car says video is unavailable (e.g. driving) the system plays the sound only.
@MainActor
final class CarPlayController: NSObject {
    static let shared = CarPlayController()

    private var interface: CPInterfaceController?
    private var watch: AnyCancellable?
    private let player = AVPlayer()
    private var queue: [Channel] = []
    private var current: Channel?
    private var commandsReady = false
    private var phoneWatch: AnyCancellable?

    private var store: TVStore { AppModel.shared.store }

    private let favoritesTab = CPListTemplate(title: String(localized: "Favorites"), sections: [])
    private let groupsTab = CPListTemplate(title: String(localized: "Groups"), sections: [])

    override init() {
        super.init()
        player.allowsExternalPlayback = true      // CarPlay video is delivered over AirPlay
        favoritesTab.tabImage = UIImage(systemName: "star.fill")
        groupsTab.tabImage = UIImage(systemName: "square.grid.2x2")
        favoritesTab.emptyViewTitleVariants = [String(localized: "No favorites yet")]
        groupsTab.emptyViewTitleVariants = [String(localized: "Add a playlist on your iPhone")]
        // a channel opened on the iPhone takes over: stop the car's stream
        phoneWatch = AppModel.shared.player.$channel
            .compactMap { $0 }
            .sink { [weak self] _ in
                self?.player.replaceCurrentItem(with: nil)
                self?.current = nil
            }
    }

    func connect(_ interface: CPInterfaceController) {
        self.interface = interface
        setupCommands()
        rebuild()
        let tabs = CPTabBarTemplate(templates: [favoritesTab, groupsTab])
        interface.setRootTemplate(tabs, animated: false, completion: nil)
        watch = store.objectWillChange
            .debounce(for: .seconds(1), scheduler: RunLoop.main)
            .sink { [weak self] _ in self?.rebuild() }
    }

    func disconnect() {
        interface = nil
        watch = nil
    }

    // MARK: lists

    private func rebuild() {
        let favorites = store.favoriteChannels
        let recents = store.recentChannels.filter { !store.isFavorite($0) }
        var sections: [CPListSection] = []
        if !favorites.isEmpty {
            sections.append(CPListSection(items: items(favorites, queue: favorites), header: String(localized: "Favorites"), sectionIndexTitle: nil))
        }
        if !recents.isEmpty {
            sections.append(CPListSection(items: items(recents, queue: recents), header: String(localized: "Recently Watched"), sectionIndexTitle: nil))
        }
        favoritesTab.updateSections(sections)

        var groupItems: [CPListItem] = []
        let all = CPListItem(text: String(localized: "All Channels"), detailText: "\(store.channels.count)")
        all.accessoryType = .disclosureIndicator
        all.handler = { [weak self] _, done in
            guard let self else { done(); return }
            self.push(title: String(localized: "All Channels"), channels: self.store.channels)
            done()
        }
        if !store.channels.isEmpty { groupItems.append(all) }
        for g in store.groups {
            let list = store.channels(in: g, search: "")
            let item = CPListItem(text: g, detailText: "\(list.count)")
            item.accessoryType = .disclosureIndicator
            item.handler = { [weak self] _, done in
                self?.push(title: g, channels: list)
                done()
            }
            groupItems.append(item)
        }
        groupsTab.updateSections([CPListSection(items: Array(groupItems.prefix(Self.limit)))])
    }

    private static var limit: Int { max(12, CPListTemplate.maximumItemCount) }

    private func push(title: String, channels: [Channel]) {
        let t = CPListTemplate(title: title, sections: [CPListSection(items: items(channels, queue: channels))])
        interface?.pushTemplate(t, animated: true, completion: nil)
    }

    private func items(_ channels: [Channel], queue: [Channel]) -> [CPListItem] {
        let now = Date()
        return channels.prefix(Self.limit).map { c in
            let item = CPListItem(text: c.name, detailText: store.epg.programme(for: c, at: now)?.title,
                                  image: UIImage(systemName: "tv"))
            item.isPlaying = c.id == current?.id
            item.handler = { [weak self] _, done in
                self?.play(c, queue: queue)
                done()
            }
            Task { [weak self, weak item] in
                guard let self, let url = await self.logoURL(c), let img = await LogoCache.shared.image(for: url) else { return }
                item?.setImage(img)
            }
            return item
        }
    }

    private func logoURL(_ c: Channel) async -> String? {
        if let own = c.logo, !own.isEmpty { return own }
        if let icon = store.epg.icon(for: c) { return icon }
        guard UserDefaults.standard.bool(forKey: Prefs.useLogoDB) else { return nil }
        return await LogoDatabase.shared.logoURL(name: c.name, tvgId: c.tvgId, tvgName: c.tvgName)
    }

    // MARK: playback

    private func play(_ c: Channel, queue: [Channel]) {
        AppModel.shared.player.close()            // one stream at a time: stop the iPhone player
        self.queue = queue
        current = c
        store.markPlayed(c)
        try? AVAudioSession.sharedInstance().setActive(true)
        guard let url = URL(string: c.url.trimmingCharacters(in: .whitespacesAndNewlines)) else { return }
        let ua = c.userAgent ?? store.selectedPlaylist?.userAgent
        let asset = AVURLAsset(url: url, options: [AVURLAssetHTTPUserAgentKey: ua?.isEmpty == false ? ua! : PlayerController.defaultUserAgent])
        player.replaceCurrentItem(with: AVPlayerItem(asset: asset))
        player.play()
        updateNowPlaying()
        if let interface, !(interface.topTemplate is CPNowPlayingTemplate) {
            interface.pushTemplate(CPNowPlayingTemplate.shared, animated: true, completion: nil)
        }
    }

    private func step(_ delta: Int) {
        guard let c = current, !queue.isEmpty else { return }
        let i = queue.firstIndex { $0.id == c.id } ?? 0
        play(queue[(i + delta + queue.count) % queue.count], queue: queue)
    }

    private func updateNowPlaying() {
        guard let c = current else { return }
        var info: [String: Any] = [MPMediaItemPropertyTitle: c.name, MPNowPlayingInfoPropertyIsLiveStream: true]
        if let p = store.epg.programme(for: c, at: Date()) { info[MPMediaItemPropertyArtist] = p.title }
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
    }

    private func setupCommands() {
        guard !commandsReady else { return }
        commandsReady = true
        let rc = MPRemoteCommandCenter.shared()
        rc.nextTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.step(1) }
            return .success
        }
        rc.previousTrackCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.step(-1) }
            return .success
        }
        rc.playCommand.addTarget { [weak self] _ in
            Task { @MainActor in if self?.current != nil { self?.player.play() } }
            return .success
        }
        rc.pauseCommand.addTarget { [weak self] _ in
            Task { @MainActor in self?.player.pause() }
            return .success
        }
        rc.togglePlayPauseCommand.addTarget { [weak self] _ in
            Task { @MainActor in
                guard let self, self.current != nil else { return }
                if self.player.timeControlStatus == .paused { self.player.play() } else { self.player.pause() }
            }
            return .success
        }
    }
}
