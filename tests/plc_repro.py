#!/usr/bin/env python3
"""
Live Asterisk regression tests for Debian #1151451 / Ubuntu LP#2053070:
  1. Issue #243: Transcoded G.722 <-> alaw simple_bridge call where the trunk
     switches RTP SSRC & sequence numbers backward after 183 early media or
     mid-call (plus randomized SSRC/seqno jumps). Stock Ubuntu 26.04 drops
     100% of post-switch RTP packets; patched Asterisk must pass them all.
  2. Issue #277: Plain alaw <-> alaw simple_bridge call with MixMonitor and
     JITTERBUFFER(adaptive)=default where a short packet loss at seqno > 36600
     triggers synthetic seqno=0 interpolation frames. Stock Ubuntu 26.04 drops
     all subsequent frames from MixMonitor's alaw->slin audiohook (producing a
     silent second half); patched Asterisk must record full audio to the end.

Pure Python standard library — runs inside CI against real Asterisk 22.
"""

import math
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

AST_SIP_PORT = 15060
UAC_SIP_PORT = 15061
UAS_SIP_PORT = 15062


def linear_to_alaw(sample: int) -> int:
    """ITU-T G.711 A-law encoder for a 16-bit signed PCM sample."""
    sign = 0x00 if sample >= 0 else 0x80
    if sample < 0:
        sample = -sample
    if sample > 32635:
        sample = 32635
    if sample >= 256:
        exp = 7
        mask = 0x4000
        while (sample & mask) == 0 and exp > 1:
            exp -= 1
            mask >>= 1
        mant = (sample >> (exp + 3)) & 0x0F
        byte = (exp << 4) | mant
    else:
        byte = sample >> 4
    return (byte | sign) ^ 0x55


def make_alaw_sine_frame(freq_hz: float = 1000.0, amp: float = 14000.0, frame_idx: int = 0) -> bytes:
    out = bytearray(160)
    base = frame_idx * 160
    for i in range(160):
        s = int(amp * math.sin(2.0 * math.pi * freq_hz * (base + i) / 8000.0))
        out[i] = linear_to_alaw(s)
    return bytes(out)


def rtp_packet(pt: int, seq: int, ts: int, ssrc: int, payload: bytes) -> bytes:
    header = struct.pack("!BBHII", 0x80, pt & 0x7F, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)
    return header + payload


def parse_sdp_port(msg: str) -> int:
    m = re.search(r"m=audio\s+(\d+)\s+RTP/AVP", msg)
    if not m:
        raise RuntimeError(f"No m=audio line in SDP:\n{msg}")
    return int(m.group(1))


def parse_header(msg: str, name: str) -> str:
    m = re.search(rf"(?im)^{re.escape(name)}\s*:\s*(.+?)\r?$", msg)
    return m.group(1).strip() if m else ""


def parse_to_tag(msg: str) -> str:
    to_hdr = parse_header(msg, "To")
    m = re.search(r";tag=([^;\s>]+)", to_hdr)
    return m.group(1) if m else ""


def build_sdp(rtp_port: int, pt: int, codec: str) -> str:
    return (
        "v=0\r\n"
        "o=- 1 1 IN IP4 127.0.0.1\r\n"
        "s=plc-repro\r\n"
        "c=IN IP4 127.0.0.1\r\n"
        "t=0 0\r\n"
        f"m=audio {rtp_port} RTP/AVP {pt}\r\n"
        f"a=rtpmap:{pt} {codec}/8000\r\n"
        "a=ptime:20\r\n"
        "a=sendrecv\r\n"
    )


def write_asterisk_config(cfg_dir: str, rec_dir: str) -> None:
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(rec_dir, exist_ok=True)
    mod_dir = None
    for root in ("/usr/lib/x86_64-linux-gnu/asterisk/modules", "/usr/lib/aarch64-linux-gnu/asterisk/modules", "/usr/lib/asterisk/modules"):
        if os.path.isdir(root):
            mod_dir = root
            break
    if not mod_dir:
        raise RuntimeError("Could not locate Asterisk modules directory")

    with open(os.path.join(cfg_dir, "asterisk.conf"), "w") as f:
        f.write(
            "[directories]\n"
            f"astetcdir => {cfg_dir}\n"
            f"astmoddir => {mod_dir}\n"
            f"astvarlibdir => {cfg_dir}/var\n"
            f"astdbdir => {cfg_dir}/var\n"
            f"astkeydir => {cfg_dir}/var\n"
            f"astdatadir => /usr/share/asterisk\n"
            f"astagidir => /usr/share/asterisk/agi-bin\n"
            f"astspooldir => {cfg_dir}/spool\n"
            f"astrundir => {cfg_dir}/run\n"
            f"astlogdir => {cfg_dir}/log\n"
            "[options]\n"
            "nocolor = yes\n"
        )
    for sub in ("var", "spool", "run", "log"):
        os.makedirs(os.path.join(cfg_dir, sub), exist_ok=True)

    with open(os.path.join(cfg_dir, "logger.conf"), "w") as f:
        f.write("[general]\n[logfiles]\nmessages => notice,warning,error\n")

    with open(os.path.join(cfg_dir, "rtp.conf"), "w") as f:
        f.write("[general]\nrtpstart=20000\nrtpend=20400\n")

    with open(os.path.join(cfg_dir, "modules.conf"), "w") as f:
        f.write(
            "[modules]\n"
            "autoload=yes\n"
            "noload => chan_sip.so\n"
            "noload => chan_iax2.so\n"
            "noload => chan_dahdi.so\n"
            "noload => chan_alsa.so\n"
            "noload => chan_console.so\n"
            "noload => chan_oss.so\n"
            "noload => res_hep.so\n"
            "noload => res_hep_pjsip.so\n"
            "noload => res_hep_rtcp.so\n"
            "noload => res_phoneprov.so\n"
            "noload => res_pjsip_phoneprov_provider.so\n"
            "noload => app_voicemail.so\n"
        )

    with open(os.path.join(cfg_dir, "pjsip.conf"), "w") as f:
        f.write(
            "[global]\n"
            "type=global\n"
            "endpoint_identifier_order=username,ip\n\n"
            "[transport-udp]\n"
            "type=transport\n"
            "protocol=udp\n"
            f"bind=127.0.0.1:{AST_SIP_PORT}\n\n"
            "[phone_g722]\n"
            "type=endpoint\n"
            "transport=transport-udp\n"
            "context=test\n"
            "disallow=all\n"
            "allow=g722\n"
            "direct_media=no\n"
            "rtp_symmetric=yes\n"
            "force_rport=yes\n\n"
            "[phone_alaw]\n"
            "type=endpoint\n"
            "transport=transport-udp\n"
            "context=test\n"
            "disallow=all\n"
            "allow=alaw\n"
            "direct_media=no\n"
            "rtp_symmetric=yes\n"
            "force_rport=yes\n\n"
            "[trunk_alaw]\n"
            "type=endpoint\n"
            "transport=transport-udp\n"
            "context=test\n"
            "disallow=all\n"
            "allow=alaw\n"
            "direct_media=no\n"
            "rtp_symmetric=yes\n"
            "force_rport=yes\n"
            "aors=trunk_alaw\n\n"
            "[trunk_alaw]\n"
            "type=aor\n"
            f"contact=sip:trunk_alaw@127.0.0.1:{UAS_SIP_PORT}\n"
        )

    with open(os.path.join(cfg_dir, "extensions.conf"), "w") as f:
        f.write(
            "[test]\n"
            "exten => 1000,1,NoOp(Transcoded G722-to-alaw test)\n"
            " same => n,Dial(PJSIP/trunk_alaw,30)\n"
            " same => n,Hangup()\n\n"
            "exten => 2000,1,NoOp(MixMonitor + JITTERBUFFER alaw-to-alaw test)\n"
            " same => n,Set(JITTERBUFFER(adaptive)=default)\n"
            f" same => n,MixMonitor({rec_dir}/rec.wav)\n"
            " same => n,Dial(PJSIP/trunk_alaw,30,b(jb_callee^s^1))\n"
            " same => n,Hangup()\n\n"
            "[jb_callee]\n"
            "exten => s,1,Set(JITTERBUFFER(adaptive)=default)\n"
            " same => n,Return()\n"
        )


def start_asterisk(cfg_dir: str) -> subprocess.Popen:
    conf = os.path.join(cfg_dir, "asterisk.conf")
    proc = subprocess.Popen(
        ["asterisk", "-f", "-C", conf],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(40):
        res = subprocess.run(
            ["asterisk", "-C", conf, "-rx", "core waitfullybooted"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            return proc
        time.sleep(0.5)
    proc.terminate()
    raise RuntimeError("Asterisk failed to boot within 20s")


def run_call(
    uac_user: str,
    uac_pt: int,
    uac_codec: str,
    exten: str,
    uas_behavior,
    call_id: str,
):
    """Run one full SIP+RTP call through Asterisk and return received RTP count after switch."""
    uac_sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    uas_sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    uac_rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    uas_rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for s in (uac_sip, uas_sip, uac_rtp, uas_rtp):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    uac_sip.bind(("127.0.0.1", UAC_SIP_PORT))
    uas_sip.bind(("127.0.0.1", UAS_SIP_PORT))
    uac_rtp.bind(("127.0.0.1", 0))
    uas_rtp.bind(("127.0.0.1", 0))
    uac_rtp_port = uac_rtp.getsockname()[1]
    uas_rtp_port = uas_rtp.getsockname()[1]

    uac_sip.settimeout(5.0)
    uas_sip.settimeout(5.0)
    uac_rtp.settimeout(0.05)
    uas_rtp.settimeout(0.05)

    stop_ev = threading.Event()
    measure_ev = threading.Event()
    uas_done = threading.Event()
    uas_error = []
    rx_after_switch = [0]

    def uas_thread():
        try:
            data, addr = uas_sip.recvfrom(8192)
            inv = data.decode("utf-8", "replace")
            if not inv.startswith("INVITE "):
                raise RuntimeError(f"UAS expected INVITE, got: {inv[:80]}")
            via = parse_header(inv, "Via")
            frm = parse_header(inv, "From")
            to_h = parse_header(inv, "To")
            cid = parse_header(inv, "Call-ID")
            cseq = parse_header(inv, "CSeq")
            ast_rtp_port = parse_sdp_port(inv)
            to_tag = "uastag1"
            to_tagged = f"{to_h};tag={to_tag}"

            def reply(code: int, reason: str, sdp: str = ""):
                hdrs = (
                    f"SIP/2.0 {code} {reason}\r\n"
                    f"Via: {via}\r\n"
                    f"From: {frm}\r\n"
                    f"To: {to_tagged if code > 100 else to_h}\r\n"
                    f"Call-ID: {cid}\r\n"
                    f"CSeq: {cseq}\r\n"
                    f"Contact: <sip:trunk_alaw@127.0.0.1:{UAS_SIP_PORT}>\r\n"
                )
                if sdp:
                    hdrs += f"Content-Type: application/sdp\r\nContent-Length: {len(sdp)}\r\n\r\n{sdp}"
                else:
                    hdrs += "Content-Length: 0\r\n\r\n"
                uas_sip.sendto(hdrs.encode(), addr)

            reply(100, "Trying")
            uas_sdp = build_sdp(uas_rtp_port, 8, "PCMA")
            uas_behavior(reply, uas_sdp, uas_rtp, ("127.0.0.1", ast_rtp_port), measure_ev, uas_sip)
            uas_done.set()

            # Answer BYE cleanly
            uas_sip.settimeout(4.0)
            while not stop_ev.is_set():
                try:
                    d2, a2 = uas_sip.recvfrom(8192)
                except socket.timeout:
                    break
                m2 = d2.decode("utf-8", "replace")
                if m2.startswith("BYE "):
                    bvia = parse_header(m2, "Via")
                    bfrm = parse_header(m2, "From")
                    bto = parse_header(m2, "To")
                    bcid = parse_header(m2, "Call-ID")
                    bcseq = parse_header(m2, "CSeq")
                    ok = (
                        "SIP/2.0 200 OK\r\n"
                        f"Via: {bvia}\r\nFrom: {bfrm}\r\nTo: {bto}\r\n"
                        f"Call-ID: {bcid}\r\nCSeq: {bcseq}\r\nContent-Length: 0\r\n\r\n"
                    )
                    uas_sip.sendto(ok.encode(), a2)
                    break
        except Exception as e:
            uas_error.append(e)
            uas_done.set()

    t_uas = threading.Thread(target=uas_thread, daemon=True)
    t_uas.start()

    try:
        uac_sdp = build_sdp(uac_rtp_port, uac_pt, uac_codec)
        branch = f"z9hG4bK{random.randint(100000, 999999)}"
        from_tag = f"uac{random.randint(10000, 99999)}"
        inv_msg = (
            f"INVITE sip:{exten}@127.0.0.1:{AST_SIP_PORT} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:{UAC_SIP_PORT};branch={branch};rport\r\n"
            f"From: <sip:{uac_user}@127.0.0.1>;tag={from_tag}\r\n"
            f"To: <sip:{exten}@127.0.0.1>\r\n"
            f"Call-ID: {call_id}\r\n"
            "CSeq: 1 INVITE\r\n"
            f"Contact: <sip:{uac_user}@127.0.0.1:{UAC_SIP_PORT}>\r\n"
            "Max-Forwards: 70\r\n"
            "Content-Type: application/sdp\r\n"
            f"Content-Length: {len(uac_sdp)}\r\n\r\n"
            f"{uac_sdp}"
        )
        uac_sip.sendto(inv_msg.encode(), ("127.0.0.1", AST_SIP_PORT))

        ast_uac_rtp_port = None
        remote_to_tag = ""
        contact_uri = f"sip:{exten}@127.0.0.1:{AST_SIP_PORT}"

        def uac_rtp_loop():
            seq = 100
            ts = 1600
            silence = bytes([0xD5] * 160) if uac_pt == 8 else bytes([0x00] * 160)
            next_tx = None
            while not stop_ev.is_set():
                now = time.monotonic()
                if ast_uac_rtp_port:
                    if next_tx is None:
                        next_tx = now
                    if now >= next_tx:
                        uac_rtp.sendto(rtp_packet(uac_pt, seq, ts, 0x33333333, silence), ("127.0.0.1", ast_uac_rtp_port))
                        seq = (seq + 1) & 0xFFFF
                        ts = (ts + 160) & 0xFFFFFFFF
                        next_tx += 0.020
                try:
                    pkt, _ = uac_rtp.recvfrom(2048)
                    if len(pkt) >= 12 and measure_ev.is_set():
                        rx_after_switch[0] += 1
                except socket.timeout:
                    pass

        t_rtp = threading.Thread(target=uac_rtp_loop, daemon=True)
        t_rtp.start()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            data, _ = uac_sip.recvfrom(8192)
            resp = data.decode("utf-8", "replace")
            if "m=audio" in resp and ast_uac_rtp_port is None:
                ast_uac_rtp_port = parse_sdp_port(resp)
            if resp.startswith("SIP/2.0 200 "):
                remote_to_tag = parse_to_tag(resp)
                c = parse_header(resp, "Contact")
                m = re.search(r"<([^>]+)>", c)
                if m:
                    contact_uri = m.group(1)
                ack = (
                    f"ACK {contact_uri} SIP/2.0\r\n"
                    f"Via: SIP/2.0/UDP 127.0.0.1:{UAC_SIP_PORT};branch=z9hG4bKack{random.randint(1000,9999)};rport\r\n"
                    f"From: <sip:{uac_user}@127.0.0.1>;tag={from_tag}\r\n"
                    f"To: <sip:{exten}@127.0.0.1>;tag={remote_to_tag}\r\n"
                    f"Call-ID: {call_id}\r\n"
                    "CSeq: 1 ACK\r\n"
                    "Max-Forwards: 70\r\nContent-Length: 0\r\n\r\n"
                )
                uac_sip.sendto(ack.encode(), ("127.0.0.1", AST_SIP_PORT))
                break

        assert uas_done.wait(10.0), "UAS timed out"
        time.sleep(0.15)

        bye = (
            f"BYE {contact_uri} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:{UAC_SIP_PORT};branch=z9hG4bKbye{random.randint(1000,9999)};rport\r\n"
            f"From: <sip:{uac_user}@127.0.0.1>;tag={from_tag}\r\n"
            f"To: <sip:{exten}@127.0.0.1>;tag={remote_to_tag}\r\n"
            f"Call-ID: {call_id}\r\n"
            "CSeq: 2 BYE\r\n"
            "Max-Forwards: 70\r\nContent-Length: 0\r\n\r\n"
        )
        uac_sip.sendto(bye.encode(), ("127.0.0.1", AST_SIP_PORT))
        try:
            uac_sip.recvfrom(4096)
        except socket.timeout:
            pass
    finally:
        stop_ev.set()
        t_uas.join(timeout=3.0)
        if 't_rtp' in locals():
            t_rtp.join(timeout=2.0)
        for s in (uac_sip, uas_sip, uac_rtp, uas_rtp):
            s.close()

    if uas_error:
        raise uas_error[0]
    return rx_after_switch[0]


def send_stream(sock, dst, ssrc: int, start_seq: int, start_ts: int, count: int, tone: bool = True):
    seq = start_seq
    ts = start_ts
    silence = bytes([0xD5] * 160)
    t0 = time.monotonic()
    for i in range(count):
        payload = make_alaw_sine_frame(1000.0, 14000.0, i) if tone else silence
        sock.sendto(rtp_packet(8, seq, ts, ssrc, payload), dst)
        seq = (seq + 1) & 0xFFFF
        ts = (ts + 160) & 0xFFFFFFFF
        target = t0 + (i + 1) * 0.020
        dt = target - time.monotonic()
        if dt > 0:
            time.sleep(dt)
    return seq, ts


def main() -> int:
    work = tempfile.mkdtemp(prefix="aipbx-plc-test-")
    cfg_dir = os.path.join(work, "etc")
    rec_dir = os.path.join(work, "rec")
    proc = None
    try:
        write_asterisk_config(cfg_dir, rec_dir)
        proc = start_asterisk(cfg_dir)

        # ---- Scenario 1 (Issue #243): G.722 <-> alaw SSRC/seqno switch backward ----
        def make_ssrc_switch_uas(seq_a: int, seq_b: int, mid_call: bool = False):
            def behavior(reply, sdp, rtp_sock, dst, measure_ev, sip_sock):
                reply(183, "Session Progress", sdp)
                seq, ts = send_stream(rtp_sock, dst, 0x11111111, seq_a, 10000, 25)
                reply(200, "OK", sdp)
                # Wait briefly for ACK
                time.sleep(0.15)
                if mid_call:
                    seq, ts = send_stream(rtp_sock, dst, 0x11111111, seq, ts, 25)
                measure_ev.set()
                send_stream(rtp_sock, dst, 0x22222222, seq_b, 90000, 75)
            return behavior

        print("Running Issue #243 tests (G.722 <-> alaw SSRC/seqno jump)...")
        rx_ans = run_call("phone_g722", 9, "G722", "1000", make_ssrc_switch_uas(20000, 15000, False), "plc-243-ans")
        print(f"  switch at answer (-5000 seqno): {rx_ans} / 75 RTP packets")
        assert rx_ans >= 55, f"FAIL switch at answer: only {rx_ans}/75 RTP packets"

        rx_mid = run_call("phone_g722", 9, "G722", "1000", make_ssrc_switch_uas(20000, 15000, True), "plc-243-mid")
        print(f"  switch mid-call  (-5000 seqno): {rx_mid} / 75 RTP packets")
        assert rx_mid >= 55, f"FAIL switch mid-call: only {rx_mid}/75 RTP packets"

        rng = random.Random(42)
        for i in range(6):
            sa = rng.randint(1000, 60000)
            sb = (sa - rng.randint(200, 20000)) & 0xFFFF
            rx = run_call("phone_g722", 9, "G722", "1000", make_ssrc_switch_uas(sa, sb, False), f"plc-243-rnd-{i}")
            print(f"  random backward jump #{i+1} ({sa} -> {sb}): {rx} / 75 RTP packets")
            assert rx >= 55, f"FAIL random jump #{i+1}: only {rx}/75 RTP packets"

        # ---- Scenario 2 (Issue #277): MixMonitor + JITTERBUFFER(adaptive) at seqno > 36600 ----
        print("Running Issue #277 test (alaw <-> alaw MixMonitor + JITTERBUFFER(adaptive) gap at seqno 36630)...")
        def jb_mixmonitor_uas(reply, sdp, rtp_sock, dst, measure_ev, sip_sock):
            reply(200, "OK", sdp)
            time.sleep(0.15)
            # Warm up adaptive jitterbuffer right below seqno 36630
            seq, ts = send_stream(rtp_sock, dst, 0x44444444, 36605, 50000, 25, tone=True)
            # Drop 8 packets & pause 160 ms so abstract_jb.c emits synthetic seqno=0 interpolation frames
            time.sleep(0.160)
            seq = (seq + 8) & 0xFFFF
            ts = (ts + 8 * 160) & 0xFFFFFFFF
            measure_ev.set()
            # Resume loud 1 kHz tone at seqno ~36638 (> 32769!) for 2.0 s
            send_stream(rtp_sock, dst, 0x44444444, seq, ts, 100, tone=True)

        rx_jb = run_call("phone_alaw", 8, "PCMA", "2000", jb_mixmonitor_uas, "plc-277-jb")
        print(f"  live alaw RTP after gap: {rx_jb} / 100 packets")
        assert rx_jb >= 75, f"FAIL live alaw RTP: only {rx_jb}/100"

        # Wait for MixMonitor to flush and close WAV file
        time.sleep(0.6)
        wav_path = os.path.join(rec_dir, "rec.wav")
        assert os.path.isfile(wav_path), f"MixMonitor recording not found at {wav_path}"
        with wave.open(wav_path, "rb") as wf:
            rate = wf.getframerate()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
        samples = struct.unpack(f"<{len(raw)//2}h", raw)
        assert len(samples) >= rate, f"Recording too short: {len(samples)} samples"
        tail = samples[-rate:]  # last 1.0 second (entirely after seqno 36638 gap!)
        rms_tail = math.sqrt(sum(s * s for s in tail) / len(tail))
        print(f"  MixMonitor rec.wav: {len(samples)} samples ({len(samples)/rate:.2f}s), last-1s RMS={rms_tail:.1f}")
        assert rms_tail > 1500.0, f"FAIL MixMonitor went silent after JB gap (last-1s RMS={rms_tail:.1f})"

        print("ALL PLC REGRESSION TESTS PASSED!")
        return 0
    finally:
        if proc is not None:
            conf = os.path.join(cfg_dir, "asterisk.conf")
            subprocess.run(["asterisk", "-C", conf, "-rx", "core stop now"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
