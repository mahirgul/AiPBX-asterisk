# AiPBX-asterisk

Minimal, transparent, Ed25519-signed single-patch rebuild of Ubuntu 26.04's stock `asterisk` package (`1:22.5.2~dfsg+~cs6.15.60671435-1`) that backports Debian's official fixed `2016_opus_plc.patch` (`Debian #1151451` / `Ubuntu LP#2053070`) until Ubuntu publishes an official SRU.

## Why This Exists

Ubuntu 26.04 ships `asterisk 1:22.5.2~dfsg+~cs6.15.60671435-1`, which includes an older Debian packaging patch (`debian/patches/2016_opus_plc.patch`, 2024-01-30) that injects RTP sequence-number drop logic into `main/translate.c:ast_translate()` **without** checking `path->t->native_plc` and **without** a maximum sequence-number gap cap.

In production, this causes two intermittent bugs:
1. **One-way live audio on transcoded calls ([AiPBX#243](https://github.com/mahirgul/AiPBX/issues/243)):** When a trunk/SBC switches RTP SSRC to a lower sequence number (e.g. `183 early media → 200 OK`) on a transcoded call (Opus/G.722 ↔ G.711), every subsequent frame is silently dropped as "late" until the 16-bit sequence number wraps (~11 minutes).
2. **One-sided `MixMonitor` recordings even without inter-leg transcoding ([AiPBX#277](https://github.com/mahirgul/AiPBX/issues/277)):** When adaptive `JITTERBUFFER` emits a synthetic `seqno == 0` interpolation frame on a `alaw ↔ alaw` call, `MixMonitor`'s `alaw → slin` audiohook translator is poisoned (`path->f.seqno = 0`) and drops all subsequent real RTP frames with `seqno > 32769` from the recording while live audio stays normal.

Debian fixed this in `1:24.0.0+dfsg+~cs6.17.60671434-1` by adding the `path->t->native_plc` guard and `PLC_MAX_SEQNO_GAP 50` in `debian/patches/2016_opus_plc.patch`.

## Zero Lock-In: Auto-Yields to Ubuntu SRUs & Security Updates

Our package version is strictly:

```text
1:22.5.2~dfsg+~cs6.15.60671435-1                 (Ubuntu 26.04 stock — affected)
  < 1:22.5.2~dfsg+~cs6.15.60671435-1ubuntu0~aipbx1  (this single-patch rebuild)
  < 1:22.5.2~dfsg+~cs6.15.60671435-1ubuntu0.1       (future official Ubuntu SRU / security update)
```

- **No `apt-mark hold` is ever used.**
- **Zero ABI changes:** only `main/translate.c:ast_translate()` inside `/usr/sbin/asterisk` changes; all modules (`AiPBX-g729`, `AiPBX-open-opus`, stock `asterisk-modules`) stay 100% ABI-compatible.
- The moment Ubuntu publishes `-1ubuntu0.1` (or any newer security update / SRU), standard `apt upgrade` automatically replaces this package with Ubuntu's official package.

## Exact Scope of Changes

Literally **one file** in Ubuntu's `asterisk` source package is replaced:
- `debian/patches/2016_opus_plc.patch` → replaced verbatim with Debian `salsa.debian.org/pkg-voip-team/asterisk` `debian/latest` (`patches/2016_opus_plc.patch`).

Every GitHub Release attaches:
- Reproducibly built `.deb` binaries for `amd64`, `arm64`, and `all`
- `2016_opus_plc.patch.diff` showing the exact diff from Ubuntu stock
- Complete corresponding GPL-2.0 source package (`.dsc`, `.orig.tar.*`, `.debian.tar.*`)
- `MANIFEST.tsv`, `SHA256SUMS`, and Ed25519 signature `SHA256SUMS.sig`

## Verification

Verify any downloaded release with `signing-public.pem`:

```bash
openssl pkeyutl -verify -rawin -pubin -inkey signing-public.pem \
  -in SHA256SUMS -sigfile SHA256SUMS.sig
sha256sum -c SHA256SUMS --ignore-missing
```

## Usage with AiPBX

On AiPBX servers running Ubuntu 26.04:

```bash
sudo aipbx-asterisk-plc status
sudo aipbx-asterisk-plc install
```

To revert to stock Ubuntu at any time:

```bash
sudo aipbx-asterisk-plc revert
```

## License

GNU General Public License v2.0 (matching Asterisk and Debian/Ubuntu packaging). See [`LICENSE`](LICENSE).
