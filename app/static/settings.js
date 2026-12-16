function settingsModule() {
  return {
    // Global settings modal
    showSettings: false,
    settingsCpuCount: 1,
    settings: { force_aac: false, native_flac: false, max_threads: 1, waveforms_after_import: false },
    settingsDraft: { force_aac: false, native_flac: false, max_threads: 1, waveforms_after_import: false },

    // Device settings modal (independent from global)
    showDeviceSettings: false,
    deviceSettings: null,
    deviceSettingsDraft: null,
    _deviceSettingsDevnode: null,  // devnode of the specific connected device
    _deviceSettingsDbId: null,     // DB id for offline/known device
    _deviceSettingsType: 'ipod',   // 'ipod' | 'walkman'

    // iTunesDB backups shown in the device settings modal (connected iPods only)
    dbBackups: null,

    // Known devices (for picker)
    knownDevices: null,
    _browsingOfflineDeviceId: null,  // id of the offline iPod whose library is shown

    get hasOfflineDevices() {
      return !!(this.knownDevices &&
        (this.knownDevices.ipods.some(d => !d.connected) ||
         this.knownDevices.walkmans.some(d => !d.connected)));
    },
    get offlineIpods() {
      return this.knownDevices ? this.knownDevices.ipods.filter(d => !d.connected) : [];
    },
    get offlineWalkmans() {
      return this.knownDevices ? this.knownDevices.walkmans.filter(d => !d.connected) : [];
    },

    get _deviceLabel() {
      if (this._deviceSettingsDevnode) {
        // Prefer the human name from the library (loaded for this device)
        if (this.library?.ipod_name && this.selectedDevnode === this._deviceSettingsDevnode)
          return this.library.ipod_name;
        // Fall back: look up by ipod_db_id stored on the DeviceInfo
        const dev = this.devices.find(d => d.devnode === this._deviceSettingsDevnode);
        const dbId = dev?.ipod_db_id ?? dev?.walkman_db_id;
        if (dbId != null) {
          const list = dev?.is_walkman ? (this.knownDevices?.walkmans || []) : (this.knownDevices?.ipods || []);
          const known = list.find(d => d.id === dbId);
          if (known) return known.ipod_name || known.marketing_name || known.model || 'iPod';
        }
        return this._deviceSettingsDevnode;
      }
      if (this._deviceSettingsDbId != null) {
        const list = this._deviceSettingsType === 'ipod'
          ? (this.knownDevices?.ipods || [])
          : (this.knownDevices?.walkmans || []);
        const dev = list.find(d => d.id === this._deviceSettingsDbId);
        return (this._deviceSettingsType === 'ipod'
          ? (dev?.ipod_name || dev?.model)
          : (dev?.marketing_name || dev?.model))
          || (this._deviceSettingsType === 'ipod' ? 'iPod' : 'WALKMAN');
      }
      return 'Device';
    },

    async loadSettings() {
      try {
        const r = await fetch('/settings');
        if (!r.ok) return;
        const data = await r.json();
        this.settingsCpuCount = data.cpu_count;
        this.settings = { force_aac: data.force_aac, native_flac: data.native_flac, max_threads: data.max_threads,
                          waveforms_after_import: !!data.waveforms_after_import };
        this.settingsDraft = { ...this.settings };
      } catch (e) { console.error('loadSettings:', e); }
    },

    async _loadKnownDevices() {
      try {
        const r = await fetch('/devices/known');
        if (!r.ok) return;
        this.knownDevices = await r.json();
      } catch (e) { console.error('_loadKnownDevices:', e); }
    },

    // Open global settings modal (from header gear)
    openSettings() {
      this.settingsDraft = { ...this.settings };
      this.showSettings = true;
      this.loadPlexStatus().then(() => this.loadPlexUsers());  // fire-and-forget refresh
    },

    // Open device settings modal from picker gear icon (connected device)
    async openDeviceSettings(devnode) {
      this.showDevicePicker = false;
      const dev = this.devices.find(d => d.devnode === devnode);
      if (dev && !dev.mounted) {
        // Unmounted iPod: is_ipod=False on backend, redirect via USB serial → UUID match.
        if (dev.usb_serial && this.knownDevices?.ipods) {
          const known = this.knownDevices.ipods.find(k => k.uuid === dev.usb_serial);
          if (known) { await this.openDeviceSettingsForKnown(known.id, 'ipod'); return; }
        }
        // Unmounted WALKMAN: redirect via walkman_db_id.
        if (dev.is_walkman && dev.walkman_db_id) {
          await this.openDeviceSettingsForKnown(dev.walkman_db_id, 'walkman'); return;
        }
      }
      this._deviceSettingsDevnode = devnode;
      this._deviceSettingsDbId = null;
      this._deviceSettingsType = dev?.is_walkman ? 'walkman' : 'ipod';
      this.deviceSettings = null;
      this.deviceSettingsDraft = null;
      this.showDeviceSettings = true;
      await this._loadDeviceSettings();
    },

    // Open device settings modal for offline/known device
    async openDeviceSettingsForKnown(dbId, deviceType) {
      this.showDevicePicker = false;
      this._deviceSettingsDevnode = null;
      this._deviceSettingsDbId = dbId;
      this._deviceSettingsType = deviceType;
      this.deviceSettings = null;
      this.deviceSettingsDraft = null;
      this.showDeviceSettings = true;
      await this._loadDeviceSettings();
    },

    async _loadDeviceSettings() {
      let url;
      if (this._deviceSettingsDbId != null) {
        url = '/devices/known/' + this._deviceSettingsDbId + '/settings?device_type=' + this._deviceSettingsType;
      } else if (this._deviceSettingsDevnode) {
        url = '/devices/device-settings?devnode=' + encodeURIComponent(this._deviceSettingsDevnode);
      } else {
        return;
      }
      try {
        const r = await fetch(url);
        if (!r.ok) return;
        this.deviceSettings = await r.json();
        this.deviceSettingsDraft = JSON.parse(JSON.stringify(this.deviceSettings));
      } catch (e) { console.error('_loadDeviceSettings:', e); }
      this._loadDbBackups();  // fire-and-forget; renders when it arrives
    },

    async _loadDbBackups() {
      this.dbBackups = null;
      const devnode = this.devSettingsConnectedDevnode;
      if (!devnode || this._deviceSettingsType === 'walkman') return;
      try {
        const r = await fetch('/devices/itunesdb-backups?devnode=' + encodeURIComponent(devnode));
        if (!r.ok) return;
        this.dbBackups = (await r.json()).backups;
      } catch (e) { console.error('_loadDbBackups:', e); }
    },

    fmtBackupTime(name) {
      const m = (name || '').match(/^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/);
      if (!m) return name;
      return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]).toLocaleString();
    },

    async restoreDbBackup(name) {
      const devnode = this.devSettingsConnectedDevnode;
      if (!devnode) return;
      if (!confirm(`Replace the iPod's database with the backup from ${this.fmtBackupTime(name)}?\n\nTracks synced since then will disappear from the library (their files stay on the device — Verify → Add missing entries can re-add them). The current database is backed up first.`)) return;
      try {
        const r = await fetch('/devices/itunesdb-restore', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ devnode, name }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { alert(data.detail || 'Restore failed'); return; }
        this.showDeviceSettings = false;
      } catch (e) { alert('Restore failed: ' + e.message); }
    },

    async dropArtworkCache() {
      if (!confirm('Delete all cached artwork files? They will be re-extracted on next library load.')) return;
      try {
        const r = await this.apiFetch('/artwork/cache/drop', { method: 'POST' });
        if (!r.ok) { alert('Failed to drop artwork cache'); return; }
        const d = await r.json();
        alert(`Artwork cache cleared (${d.removed} file${d.removed !== 1 ? 's' : ''} removed).`);
      } catch (e) { alert('Drop artwork cache failed: ' + e.message); }
    },

    async saveSettings() {
      try {
        const r = await fetch('/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(this.settingsDraft),
        });
        if (!r.ok) { alert('Failed to save settings'); return; }
        this.settings = { ...this.settingsDraft };
        this.showSettings = false;
      } catch (e) { alert('Save settings failed: ' + e.message); }
    },

    async saveDeviceSettings() {
      if (!this.deviceSettingsDraft) return;
      let url;
      if (this._deviceSettingsDbId != null) {
        url = '/devices/known/' + this._deviceSettingsDbId + '/settings?device_type=' + this._deviceSettingsType;
      } else if (this._deviceSettingsDevnode) {
        url = '/devices/device-settings?devnode=' + encodeURIComponent(this._deviceSettingsDevnode);
      } else {
        return;
      }
      try {
        const r = await fetch(url, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(this.deviceSettingsDraft),
        });
        if (!r.ok) { alert('Failed to save device settings'); return; }
        this.deviceSettings = JSON.parse(JSON.stringify(this.deviceSettingsDraft));
        this.showDeviceSettings = false;
        this._loadKnownDevices();  // refresh force_aac override used by the sync size estimate
      } catch (e) { alert('Save device settings failed: ' + e.message); }
    },

    async deleteKnownDevice(id, type) {
      const label = type === 'ipod' ? 'iPod' : 'WALKMAN';
      if (!confirm(`Remove this ${label} from the known devices list? This will delete its cached library, sync rules, and associated data.`)) return;
      try {
        const r = await fetch('/devices/known/' + id + '?device_type=' + type, { method: 'DELETE' });
        if (!r.ok) { alert('Failed to remove device'); return; }
        this.showDeviceSettings = false;
        if (this._browsingOfflineDeviceId === id) {
          this.library = null;
          this._browsingOfflineDeviceId = null;
          this._deviceIndex = null;
          this._deviceMap = null;
          this.deviceSelection = new Set();
          this.selectedArtist = null;
          this.selectedAlbum = null;
        }
        await this._loadKnownDevices();
      } catch (e) { alert('Remove failed: ' + e.message); }
    },

    async browseOfflineLibrary(deviceId, deviceType = 'ipod') {
      try {
        const r = await fetch('/devices/offline-library?device_id=' + deviceId + '&device_type=' + deviceType);
        if (!r.ok) { alert('No cached library for this device'); return; }
        const lib = await r.json();
        this.library = lib;
        this._browsingOfflineDeviceId = deviceId;
        this.selectedDevnode = null;
        this._deviceIndex = null;
        this._deviceMap = null;
        this.showDevicePicker = false;
        if (this.selectedSourceId) this._initSrcChecked();
      } catch (e) { alert('Failed to load offline library: ' + e.message); }
    },

    async renameIpod(name) {
      const devnode = this.devSettingsConnectedDevnode;
      if (!devnode || !name) return;
      try {
        const r = await fetch('/devices/rename', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ devnode, name }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { alert(data.detail || 'Rename failed'); return; }
        this.showDeviceSettings = false;
        // Header/library name refreshes via the op-done SSE refresh.
      } catch (e) { alert('Rename failed: ' + e.message); }
    },

    async runAutoSync() {
      const devnode = this.devSettingsConnectedDevnode;
      if (!devnode) return;
      try {
        const r = await fetch('/auto-sync', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ devnode }),
        });
        const data = await r.json();
        if (!r.ok) { alert(data.detail || 'Auto-sync failed'); return; }
        if (data.queued === 0) { alert(data.message || 'Nothing to sync — all content is already on the device.'); return; }
        this.showDeviceSettings = false;
      } catch (e) { alert('Auto-sync failed: ' + e.message); }
    },

    // Devnode usable for device operations from the settings modal. The modal
    // may have been opened via the known-devices path (unmounted iPods redirect
    // there because settings need the DB id) — resolve back to the connected
    // device so verify / check-fs work; the backend mounts on demand.
    get devSettingsConnectedDevnode() {
      if (this._deviceSettingsDevnode) return this._deviceSettingsDevnode;
      if (this._deviceSettingsDbId == null) return null;
      if (this._deviceSettingsType === 'walkman') {
        return this.devices.find(d => d.walkman_db_id === this._deviceSettingsDbId)?.devnode || null;
      }
      const byId = this.devices.find(d => d.ipod_db_id === this._deviceSettingsDbId);
      if (byId) return byId.devnode;
      const uuid = this.knownDevices?.ipods?.find(k => k.id === this._deviceSettingsDbId)?.uuid;
      if (!uuid) return null;
      return this.devices.find(d => d.usb_serial === uuid)?.devnode || null;
    },

    async runVerify(mode) {
      const devnode = this.devSettingsConnectedDevnode;
      if (!devnode) return;
      if (mode === 'delete' && !confirm('Remove all iTunesDB entries that have no corresponding file on device?\n\nThis cannot be undone.')) return;
      try {
        const r = await fetch('/library/verify', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ devnode, mode }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { alert(data.detail || 'Verify failed'); return; }
        this.showDeviceSettings = false;
      } catch (e) { alert('Verify failed: ' + e.message); }
    },

    async runCheckFs() {
      const devnode = this.devSettingsConnectedDevnode;
      if (!devnode) return;
      if (!confirm('Unmount device, run filesystem check (fsck), then remount.\n\nThis may take several minutes. Continue?')) return;
      try {
        const r = await fetch('/library/check-fs', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ devnode }),
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) { alert(data.detail || 'Filesystem check failed'); return; }
        this.showDeviceSettings = false;
      } catch (e) { alert('Filesystem check failed: ' + e.message); }
    },

    // Tri-state per-device override (force_aac, native_flac): null = global → 1 → 0 → null
    cycleDeviceOverride(key) {
      if (!this.deviceSettingsDraft) return;
      const cur = this.deviceSettingsDraft[key] ?? null;
      this.deviceSettingsDraft[key] = cur === null ? 1 : cur === 1 ? 0 : null;
    },

    deviceOverrideLabel(key) {
      if (!this.deviceSettingsDraft) return '';
      const v = this.deviceSettingsDraft[key] ?? null;
      if (v === null) return 'Global default';
      return v ? 'Always on' : 'Always off';
    },

    syncRuleSources(mediaType) {
      return (this.sources || []).filter(s => s.type === mediaType);
    },
  };
}
