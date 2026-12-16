function utilsModule() {
  return {
    fmtDur(ms) {
      if (!ms) return '—';
      const s = Math.round(ms / 1000);
      return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    },

    fmtTime(s) {
      if (!s || isNaN(s) || !isFinite(s)) return '—';
      s = Math.floor(s);
      return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    },

    fmtTotalDur(tracks) {
      const ms = (tracks || []).reduce((s, t) => s + t.duration_ms, 0);
      const s = Math.round(ms / 1000);
      const h = Math.floor(s / 3600);
      const m = Math.floor((s % 3600) / 60);
      return h > 0 ? `${h} hr ${m} min` : `${m} min`;
    },

    fmtShort(ft) {
      if (!ft) return '?';
      if (ft.includes('Apple Lossless') || ft.includes('ALAC')) return 'ALAC';
      if (ft.includes('AAC'))  return 'AAC';
      if (ft.includes('MP3') || ft.includes('MPEG')) return 'MP3';
      if (ft.includes('WAV'))  return 'WAV';
      if (ft.includes('AIFF')) return 'AIFF';
      return ft.split(' ')[0].slice(0, 5).toUpperCase();
    },

    _fmtClassFor(label) {
      return { ALAC: 'fmt-alac', FLAC: 'fmt-flac', AAC: 'fmt-aac', MP3: 'fmt-mp3', WAV: 'fmt-wav', AIFF: 'fmt-aiff', OGG: 'fmt-ogg', OPUS: 'fmt-ogg' }[label] || 'fmt-other';
    },

    fmtClass(ft) { return this._fmtClassFor(this.fmtShort(ft)); },

    fmtRating(r) {
      if (!r) return '—';
      const stars = Math.round(r / 20);
      return '★'.repeat(stars) + '☆'.repeat(5 - stars);
    },

    fmtRatingStars(s) {
      if (!s) return '—';
      return '★'.repeat(s) + '☆'.repeat(5 - s);
    },

    fmtQuality(t) {
      const fmt = this.fmtShort(t.filetype);
      if (['ALAC', 'WAV', 'AIFF', 'FLAC'].includes(fmt))
        return t.samplerate ? (t.samplerate / 1000).toFixed(1) + ' kHz' : '—';
      return t.bitrate ? t.bitrate + ' kbps' : '—';
    },

    fmtDate(ts) {
      if (!ts) return '—';
      return new Date(ts * 1000).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
    },

    fmtPubDate(d) {
      if (!d) return '';
      const s = String(d).trim();
      const full = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
      if (full) {
        const dt = new Date(+full[1], +full[2] - 1, +full[3]);
        return dt.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
      }
      const ym = s.match(/^(\d{4})-(\d{2})/);
      if (ym) {
        const dt = new Date(+ym[1], +ym[2] - 1, 1);
        return dt.toLocaleDateString(undefined, { year: 'numeric', month: 'short' });
      }
      return s.slice(0, 4) || '';
    },

    fmtAgo(ts) {
      if (!ts) return '';
      const diff = Date.now() / 1000 - ts;
      if (diff < 60)    return 'just now';
      if (diff < 3600)  return Math.floor(diff / 60) + 'm ago';
      if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
      return Math.floor(diff / 86400) + 'd ago';
    },

    fmtOpDuration(op) {
      const s = op?.duration_s ?? (op?.finished_at ? op.finished_at - op.started_at : null);
      if (!s) return '';
      if (s < 60) return Math.round(s) + 's';
      const m = Math.floor(s / 60), sec = Math.round(s % 60);
      return sec ? `${m}m ${sec}s` : `${m}m`;
    },

    // Albums column presentation: 'list' | 'grid'. Shared by device + source panes.
    albumView: localStorage.getItem('nastune-album-view') || 'list',
    toggleAlbumView() {
      this.albumView = this.albumView === 'grid' ? 'list' : 'grid';
      localStorage.setItem('nastune-album-view', this.albumView);
    },

    opKindLabel(kind, form = 'noun') {
      const m = {
        sync: ['Sync', 'Syncing…'],
        delete: ['Delete', 'Deleting…'],
        verify: ['Verify', 'Verifying…'],
        check_fs: ['Check FS', 'Checking FS…'],
        playlist_delete: ['Playlist delete', 'Deleting playlist…'],
        playlist_edit: ['Playlist edit', 'Updating playlist…'],
        smart_playlist: ['Smart playlist', 'Writing smart playlist…'],
        restore_db: ['DB restore', 'Restoring database…'],
        init_ipod: ['Initialize', 'Initializing iPod…'],
        rename_device: ['Rename', 'Renaming iPod…'],
      };
      const e = m[kind] || ['Sync', 'Syncing…'];
      return form === 'progressive' ? e[1] : e[0];
    },

    fmtSize(bytes) {
      if (!bytes) return '0 B';
      if (bytes < 1024) return bytes + ' B';
      if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
      if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + ' MB';
      return (bytes / 1073741824).toFixed(2) + ' GB';
    },

    artStyle(t) {
      return this.gradientFor(t ? t.title + t.id : '');
    },

    gradientFor(seed) {
      const palettes = [
        '#1a2a4a,#0c1220', '#2a1a40,#160c28', '#1a3828,#0c2018',
        '#3a281a,#28180c', '#1a1a3a,#0c0c20', '#381a1c,#200c0e',
        '#1a3838,#0c2020', '#2a2818,#1c1c0c',
      ];
      let h = 0;
      for (const c of String(seed)) h = ((h << 5) - h + c.charCodeAt(0)) | 0;
      const [c1, c2] = palettes[Math.abs(h) % palettes.length].split(',');
      return `background:linear-gradient(145deg,${c1} 0%,${c2} 100%)`;
    },

    _normStr(s) {
      // NFD-decompose so accented chars shed their diacritic (ö→o, é→e),
      // then keep only ASCII alphanumerics. Everything else (punctuation,
      // Unicode hyphens/apostrophes/quotes, remaining non-ASCII) collapses
      // to a space, so no variant list is needed.
      // If normalization yields empty (e.g. artist "#####", Cyrillic, CJK),
      // fall back to the raw lowercase string so those names stay distinct.
      // Must return exactly what Python norm_str (track_key.py) returns.
      const raw = (s || '').trim().toLowerCase();
      const norm = raw
        .normalize('NFD')
        .replace(/\p{Mn}/gu, '')  // strip combining marks (same set as Python's 'Mn')
        .replace(/[^a-z0-9]+/g, ' ')
        .trim();
      return norm || raw;
    },

    _trackKey(artist, album, track_nr, title, disc_nr) {
      const a  = this._normStr(artist);
      const al = this._normStr(album);
      const t  = this._normStr(title);
      const d  = disc_nr != null && disc_nr > 1 ? disc_nr + '.' : '';
      // Multi-disc: use title, not track_nr. iPod/iTunes stores global track numbers
      // (disc 2 track 1 → nr 11) while file tags store per-disc numbers (nr 1).
      const part = d ? t : (track_nr != null && track_nr > 0 ? String(track_nr) : t);
      return a + '|||' + al + '|||' + d + part;
    },

    srcFmtShort(t) {
      if (t.codec) {
        if (t.codec === 'alac') return 'ALAC';
        if (t.codec.startsWith('mp4a') || t.codec === 'aac') return 'AAC';
      }
      const ext = (t.path || '').split('.').pop().toLowerCase();
      const map = { mp3: 'MP3', m4a: 'AAC', aac: 'AAC', flac: 'FLAC', aiff: 'AIFF', aif: 'AIFF', wav: 'WAV', ogg: 'OGG', oga: 'OGG', opus: 'OPUS' };
      return map[ext] || ext.toUpperCase().slice(0, 5) || '?';
    },

    srcFmtClass(t) { return this._fmtClassFor(this.srcFmtShort(t)); },

    srcQuality(t) {
      const fmt = this.srcFmtShort(t);
      if (['ALAC', 'FLAC', 'WAV', 'AIFF'].includes(fmt)) {
        const khz = t.samplerate ? (t.samplerate / 1000).toFixed(1) + ' kHz' : '';
        const bit = t.bits_per_sample ? t.bits_per_sample + '-bit' : '';
        return [bit, khz].filter(Boolean).join(' / ') || '—';
      }
      return t.bitrate ? t.bitrate + ' kbps' : '—';
    },

    sourceDotClass(s) {
      if (!s) return 'src-dot-pending';
      return { done: 'src-dot-done', scanning: 'src-dot-scanning', error: 'src-dot-error' }[s.scan_status] || 'src-dot-pending';
    },

    themeMode: localStorage.getItem('nastune-theme') || 'auto',

    setTheme(mode) {
      this.themeMode = mode;
      localStorage.setItem('nastune-theme', mode);
      const isLight = mode === 'light' ||
        (mode === 'auto' && matchMedia('(prefers-color-scheme: light)').matches);
      document.documentElement.classList.toggle('light', isLight);
    },

    initTheme() {
      matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => {
        if (this.themeMode === 'auto') this.setTheme('auto');
      });
    },

    authExpired: false,

    _onAuthExpired() {
      if (this.authExpired) return;
      this.authExpired = true;
    },

    async _probeAuth() {
      try {
        const r = await fetch('/devices', { redirect: 'manual' });
        if (r.type === 'opaqueredirect') this._onAuthExpired();
      } catch { /* network down, not auth */ }
    },

    async apiFetch(url, options) {
      const r = await fetch(url, options);
      const ct = r.headers.get('content-type') || '';
      if (r.type === 'opaque' || ct.includes('text/html')) {
        this._onAuthExpired();
        throw new Error('auth_expired');
      }
      return r;
    },

    showChangelog: false,
    changelogHtml: '',

    async openChangelog() {
      this.showChangelog = true;
      if (this.changelogHtml) return;
      try {
        const r = await fetch('/changelog');
        const text = await r.text();
        this.changelogHtml = this._mdLite(text);
      } catch (e) {
        this.changelogHtml = '<p>Failed to load changelog.</p>';
      }
    },

    // Tiny markdown-lite renderer for CHANGELOG.md: headings, hr, bullet
    // lists, bold, and inline code. Not a general-purpose parser — just
    // enough for this file's own formatting conventions.
    _mdLite(text) {
      const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      const inline = s => esc(s)
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
        .replace(/`(.+?)`/g, '<code>$1</code>');

      const lines = text.split('\n');
      let html = '';
      let inList = false;
      const closeList = () => { if (inList) { html += '</ul>'; inList = false; } };

      for (const line of lines) {
        if (/^---\s*$/.test(line)) { closeList(); html += '<hr>'; continue; }
        let m = line.match(/^##\s+(.*)/);
        if (m) { closeList(); html += `<h2>${inline(m[1])}</h2>`; continue; }
        m = line.match(/^###\s+(.*)/);
        if (m) { closeList(); html += `<h3>${inline(m[1])}</h3>`; continue; }
        m = line.match(/^-\s+(.*)/);
        if (m) {
          if (!inList) { html += '<ul>'; inList = true; }
          html += `<li>${inline(m[1])}</li>`;
          continue;
        }
        if (!line.trim()) { closeList(); continue; }
        closeList();
        html += `<p>${inline(line)}</p>`;
      }
      closeList();
      return html;
    },
  };
}
