//! Opening the direct path. Both sides meet once over the provider's relay (a few lines of text), then everything is UDP between them.
//! Attempt 0 tries the exact local interface that carried the TCP handshake first (works across loopback, LAN, any VPN/overlay, or direct public IP
//! without STUN latency or CIDR heuristics). If that direct path cannot open (for example, both peers behind NAT or a proxied TCP relay), subsequent
//! attempts fall back to STUN NAT traversal on fresh UDP sockets so Attempt 0 never disturbs NAT port mappings.
use crate::{Link, Opts};
use std::io::{BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpListener, TcpStream, ToSocketAddrs, UdpSocket};
use std::time::{Duration, Instant};
const STUN: [&str; 2] = ["stun.l.google.com:19302", "stun.cloudflare.com:3478"];
const WAYS: usize = 5;
const DIRECT_WAIT_CLIENT: Duration = Duration::from_millis(600);
const DIRECT_WAIT_SERVER: Duration = Duration::from_millis(750);
const NAT_WAIT_CLIENT: Duration = Duration::from_millis(1300);
const NAT_WAIT_SERVER: Duration = Duration::from_millis(1450);

/// Our address as the outside sees it, from each server that answers.
pub fn outside(u: &UdpSocket) -> Vec<SocketAddr> {
    if u.local_addr().ok().is_some_and(|a| a.is_ipv6()) {
        return vec![];
    }
    let mut out = vec![];
    let mut ids = vec![];
    for (i, s) in STUN.iter().enumerate() {
        let Some(a) = s.to_socket_addrs().ok().and_then(|mut x| x.find(|a| a.is_ipv4())) else { continue };
        let mut q = vec![0, 1, 0, 0, 0x21, 0x12, 0xA4, 0x42];
        let t = Instant::now().elapsed().as_nanos() as u64 ^ (u as *const _ as u64) ^ std::process::id() as u64;
        q.extend([i as u8 + 1; 4]);
        q.extend(t.to_le_bytes());
        if u.send_to(&q, a).is_ok() {
            ids.push(q[8..20].to_vec());
        }
    }
    let end = Instant::now() + Duration::from_millis(1500);
    let mut b = [0u8; 1500];
    let mut n_ok = 0;
    u.set_read_timeout(Some(Duration::from_millis(100))).ok();
    while n_ok < ids.len() && Instant::now() < end {
        let Ok((n, _)) = u.recv_from(&mut b) else { continue };
        if n < 20 || !ids.iter().any(|i| i[..] == b[8..20]) { continue }
        let mut i = 20;
        n_ok += 1;
        while i + 4 <= n {
            let (t, l) = (u16::from_be_bytes([b[i], b[i + 1]]), u16::from_be_bytes([b[i + 2], b[i + 3]]) as usize);
            if t == 0x20 && i + 12 <= n {
                let p = u16::from_be_bytes([b[i + 6], b[i + 7]]) ^ 0x2112;
                let a = SocketAddr::from(([b[i + 8] ^ 0x21, b[i + 9] ^ 0x12, b[i + 10] ^ 0xA4, b[i + 11] ^ 0x42], p));
                if !out.contains(&a) { out.push(a) }
            }
            i += 4 + l + (4 - l % 4) % 4;
        }
    }
    out
}

fn ttl(u: &UdpSocket, v: u32) { let _ = u.set_ttl(v); }
fn line(r: &mut impl BufRead) -> Result<String, String> { let mut s = String::new(); match r.read_line(&mut s) { Ok(0) => Err("the other side hung up".into()), Ok(_) => Ok(s.trim().into()), Err(e) => Err(e.to_string()) } }
fn addrs(s: &str) -> Vec<SocketAddr> { s.split_whitespace().skip(1).filter_map(|x| x.parse().ok()).collect() }
fn join(v: &[SocketAddr]) -> String { v.iter().map(|a| a.to_string()).collect::<Vec<_>>().join(" ") }
/// Keeps strangers who find the relay's port from taking the session; checked once, when meeting.
fn key() -> String { std::env::var("LIVE_KEY").unwrap_or_default() }

fn udp_v4_wildcard() -> Result<UdpSocket, String> {
    UdpSocket::bind("0.0.0.0:0").map_err(|e| e.to_string())
}

fn udp_wildcard(ipv6: bool) -> Result<UdpSocket, String> {
    UdpSocket::bind(if ipv6 { "[::]:0" } else { "0.0.0.0:0" }).map_err(|e| e.to_string())
}

/// Concrete local SocketAddr (with port 0) for the TCP connection's interface, preserving IPv6 scope_id
/// and unwrapping IPv4-mapped IPv6 addresses to plain IPv4.
fn local_bind_addr(t: &TcpStream) -> Option<SocketAddr> {
    match t.local_addr().ok()? {
        SocketAddr::V4(v4) => Some(SocketAddr::V4(std::net::SocketAddrV4::new(*v4.ip(), 0))),
        SocketAddr::V6(v6) => {
            if let Some(ip4) = v6.ip().to_ipv4_mapped() {
                Some(SocketAddr::V4(std::net::SocketAddrV4::new(ip4, 0)))
            } else {
                Some(SocketAddr::V6(std::net::SocketAddrV6::new(*v6.ip(), 0, 0, v6.scope_id())))
            }
        }
    }
}

/// Bind UDP for one attempt.
/// Attempt 0 (direct_only): bind to the TCP interface's exact local address (preserving IPv6 scope_id)
/// so multihomed hosts emit matching source IPs on LAN/VPN/direct links without STUN.
/// Fallback attempts (!direct_only): always bind IPv4 wildcard ("0.0.0.0:0") so IPv4 STUN NAT traversal
/// still works even behind dual-stack IPv6-frontend -> IPv4-backend TCP proxies.
fn udp_for_attempt(t: &TcpStream, direct_only: bool) -> Result<UdpSocket, String> {
    if !direct_only {
        return udp_v4_wildcard();
    }
    if let Some(bind_addr) = local_bind_addr(t) {
        if let Ok(u) = UdpSocket::bind(bind_addr) {
            return Ok(u);
        }
        return udp_wildcard(bind_addr.is_ipv6());
    }
    udp_v4_wildcard()
}

/// Local UDP endpoint on the exact interface that carried the TCP connection, when IP families match.
fn local_udp(t: &TcpStream, u: &UdpSocket) -> Option<SocketAddr> {
    let mut addr = local_bind_addr(t)?;
    let udp_local = u.local_addr().ok()?;
    if addr.is_ipv4() != udp_local.is_ipv4() {
        return None;
    }
    addr.set_port(udp_local.port());
    Some(addr)
}

fn merge_candidates(local: Option<SocketAddr>, stun: Vec<SocketAddr>, direct_only: bool) -> Vec<SocketAddr> {
    if direct_only {
        return local.into_iter().collect();
    }
    let mut out = stun;
    if let Some(a) = local {
        if !out.contains(&a) {
            out.push(a);
        }
    }
    out
}

fn candidates(t: &TcpStream, u: &UdpSocket, direct_only: bool) -> Vec<SocketAddr> {
    let local = local_udp(t, u);
    let stun = if direct_only { vec![] } else { outside(u) };
    merge_candidates(local, stun, direct_only)
}

fn same_family(u: &UdpSocket, peer: &SocketAddr) -> bool {
    u.local_addr().ok().is_none_or(|a| a.is_ipv4() == peer.is_ipv4())
}

fn resolve_peer_addr(local_scope_id: u32, peer: SocketAddr) -> SocketAddr {
    match peer {
        SocketAddr::V6(mut v6) if (v6.ip().segments()[0] & 0xffc0) == 0xfe80 => {
            v6.set_scope_id(local_scope_id);
            SocketAddr::V6(v6)
        }
        other => other,
    }
}

fn local_v6_scope_id(t: &TcpStream) -> u32 {
    match local_bind_addr(t) {
        Some(SocketAddr::V6(v6)) => v6.scope_id(),
        _ => 0,
    }
}

fn send_matching(u: &UdpSocket, buf: &[u8], peers: &[SocketAddr], local_scope_id: u32) {
    for p in peers {
        let target = resolve_peer_addr(local_scope_id, *p);
        if same_family(u, &target) {
            let _ = u.send_to(buf, target);
        }
    }
}

fn forced_way() -> Option<Option<std::ops::RangeInclusive<u32>>> {
    let upstream_index = [None, Some(2..=8), None, Some(2..=4), Some(4..=12)];
    std::env::var("LIVE_WAY")
        .ok()
        .and_then(|x| x.parse::<usize>().ok())
        .and_then(|i| upstream_index.get(i).cloned())
}

/// How to open, per attempt.
/// Default schedule: Attempt 0 is direct-first (no STUN, immediate probe on the TCP interface);
/// Attempts 1..WAYS fall back to IPv4 STUN + local backup with NAT traversal.
/// LIVE_WAY preserves upstream's exact 0..4 index mapping: [None, 2..=8, None, 2..=4, 4..=12].
fn ways() -> (Vec<Option<std::ops::RangeInclusive<u32>>>, bool) {
    if let Some(chosen) = forced_way() {
        return (vec![chosen; WAYS], true);
    }
    (vec![None, None, Some(2..=8), Some(2..=4), Some(4..=12)], false)
}

/// Client: meet the server behind `relay` ("host:port") and open the path. -> (relay connection, socket, the server's address)
fn meet(relay: &str, what: &str) -> Result<(BufReader<TcpStream>, UdpSocket, SocketAddr), String> {
    let a = relay.to_socket_addrs().map_err(|e| e.to_string())?.next().ok_or("unknown relay")?;
    let t = TcpStream::connect_timeout(&a, Duration::from_secs(10)).map_err(|e| e.to_string())?;
    t.set_nodelay(true).ok();
    t.set_read_timeout(Some(Duration::from_secs(15))).ok();
    let mut w = t.try_clone().map_err(|e| e.to_string())?;
    let mut r = BufReader::new(t);
    let (schedule, forced_nat) = ways();
    writeln!(w, "{what}:{}{}", key(), if forced_nat { " nat" } else { "" }).map_err(|e| e.to_string())?;
    let scope_id = local_v6_scope_id(&w);
    let mut seen = vec![];
    for (attempt, way) in schedule.into_iter().enumerate() {
        let direct_only = attempt == 0 && !forced_nat;
        let u = udp_for_attempt(&w, direct_only)?;
        let mine = candidates(&w, &u, direct_only);
        let theirs = addrs(&line(&mut r)?);
        seen.push((mine.len(), theirs.len()));
        if let Some(reach) = way.clone() {
            for v in reach {
                ttl(&u, v);
                send_matching(&u, b"op", &theirs, scope_id);
            }
            ttl(&u, 64);
        }
        writeln!(w, "at {}", join(&mine)).map_err(|e| e.to_string())?;
        let wait = if direct_only { DIRECT_WAIT_CLIENT } else { NAT_WAIT_CLIENT };
        let (t0, mut b) = (Instant::now(), [0u8; 64]);
        u.set_read_timeout(Some(Duration::from_millis(25))).ok();
        while t0.elapsed() < wait {
            if direct_only || (way.is_none() && t0.elapsed() > Duration::from_millis(200)) {
                send_matching(&u, b"hi", &theirs, scope_id);
            }
            if let Ok((2, p)) = u.recv_from(&mut b) {
                if &b[..2] == b"hi" || &b[..2] == b"yo" {
                    for _ in 0..3 { let _ = u.send_to(b"yo", p); }
                    writeln!(w, "open").ok();
                    if std::env::var("LIVE_SAY").is_ok() {
                        eprintln!("livenet: open on attempt {attempt} (direct_only={direct_only}, way={way:?}), candidates (here, there) {seen:?}");
                    }
                    return Ok((r, u, p));
                }
            }
        }
        writeln!(w, "again").map_err(|e| e.to_string())?;
    }
    Err(format!("the direct path did not open (candidates here and there, per attempt: {seen:?})"))
}

/// The direct round trip to a server, in microseconds (median of 25).
pub fn probe(relay: &str) -> Result<u64, String> {
    let (_r, u, p) = meet(relay, "probe")?;
    let mut v = vec![];
    let mut b = [0u8; 64];
    u.set_read_timeout(Some(Duration::from_millis(300))).ok();
    for i in 0..25u8 {
        let t = Instant::now();
        let _ = u.send_to(&[b'e', i, 0, 0], p);
        while let Ok((n, _)) = u.recv_from(&mut b) {
            if n == 4 && b[0] == b'e' && b[1] == i {
                v.push(t.elapsed().as_micros() as u64);
                break;
            }
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    for _ in 0..3 { let _ = u.send_to(b"done", p); }
    v.sort();
    if v.is_empty() { Err("no answer on the direct path".into()) } else { Ok(v[v.len() / 2]) }
}

pub fn connect(relay: &str, o: Opts) -> Result<Link, String> {
    let (_r, u, p) = meet(relay, "session")?;
    std::thread::sleep(Duration::from_millis(150));
    Link::open(u, p, false, o)
}

/// Takes sessions and answers probes, every connection on its own thread: one that says nothing holds up nobody else.
pub struct Listener(std::sync::Mutex<std::sync::mpsc::Receiver<Link>>);
impl Listener {
    /// On every address, or only on the one in LIVE_BIND.
    pub fn new(port: u16, o: Opts) -> Result<Self, String> {
        let l = TcpListener::bind((std::env::var("LIVE_BIND").as_deref().unwrap_or("0.0.0.0"), port)).map_err(|e| e.to_string())?;
        let (tx, rx) = std::sync::mpsc::channel();
        let open = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        std::thread::spawn(move || for t in l.incoming() {
            let Ok(t) = t else { std::thread::sleep(Duration::from_millis(20)); continue };
            use std::sync::atomic::Ordering::SeqCst;
            if open.fetch_add(1, SeqCst) >= 64 { open.fetch_sub(1, SeqCst); continue }
            let (tx, open) = (tx.clone(), open.clone());
            std::thread::spawn(move || {
                match Listener::serve(t, o) {
                    Ok(Some(l)) => { let _ = tx.send(l); }
                    Ok(None) => {}
                    Err(e) => eprintln!("livenet: {e}"),
                }
                open.fetch_sub(1, SeqCst);
            });
        });
        Ok(Listener(std::sync::Mutex::new(rx)))
    }
    /// The next session, if one comes within `wait`.
    pub fn accept(&self, wait: Duration) -> Option<Link> { self.0.lock().unwrap().recv_timeout(wait).ok() }
    fn serve(t: TcpStream, o: Opts) -> Result<Option<Link>, String> {
        t.set_nonblocking(false).ok();
        t.set_nodelay(true).ok();
        t.set_read_timeout(Some(Duration::from_secs(8))).ok();
        let mut w = t.try_clone().map_err(|e| e.to_string())?;
        let mut r = BufReader::new(t);
        let raw = line(&mut r)?;
        // Accept optional " nat" (client forced LIVE_WAY) or legacy " near" suffix without IP-range heuristics.
        let (what, client_nat) = match raw.strip_suffix(" nat") {
            Some(w) => (w, true),
            None => (raw.strip_suffix(" near").unwrap_or(&raw), false),
        };
        let (what, k) = what.split_once(':').map(|(a, b)| (a.to_string(), b.to_string())).unwrap_or((what.to_string(), String::new()));
        if k != key() { return Err("wrong key".into()) }
        if what != "probe" && what != "session" { return Err("not one of ours".into()) }
        let scope_id = local_v6_scope_id(&w);
        let mut open = None;
        let force_nat = client_nat || forced_way().is_some();
        for attempt in 0..WAYS {
            let direct_only = attempt == 0 && !force_nat;
            let u = udp_for_attempt(&w, direct_only)?;
            let mine = candidates(&w, &u, direct_only);
            writeln!(w, "at {}", join(&mine)).map_err(|e| e.to_string())?;
            let theirs = addrs(&line(&mut r)?);
            let wait = if direct_only { DIRECT_WAIT_SERVER } else { NAT_WAIT_SERVER };
            let (end, mut b, mut peer) = (Instant::now() + wait, [0u8; 64], None);
            u.set_read_timeout(Some(Duration::from_millis(20))).ok();
            while peer.is_none() && Instant::now() < end {
                send_matching(&u, b"hi", &theirs, scope_id);
                while let Ok((n, p)) = u.recv_from(&mut b) {
                    if n == 2 && (&b[..2] == b"yo" || &b[..2] == b"hi") {
                        for _ in 0..3 { let _ = u.send_to(b"yo", p); }
                        peer = Some(p);
                        break;
                    }
                }
            }
            if line(&mut r)? == "open" {
                if let Some(p) = peer { open = Some((u, p)); }
                break;
            }
        }
        let mut b = [0u8; 64];
        let Some((u, p)) = open else { return Err("the direct path did not open".into()) };
        if what == "session" { return Link::open(u, p, true, o).map(Some) }
        u.set_read_timeout(Some(Duration::from_secs(1))).ok();
        while let Ok((n, p)) = u.recv_from(&mut b) {
            if &b[..n] == b"done" { break }
            if n == 4 { let _ = u.send_to(&b[..n], p); }
        }
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn merge_candidates_is_network_agnostic_and_deduplicated() {
        let overlay: SocketAddr = "100.64.10.2:41000".parse().unwrap();
        let vpn: SocketAddr = "198.18.5.9:41000".parse().unwrap();
        let public: SocketAddr = "203.0.113.10:41000".parse().unwrap();
        let wan: SocketAddr = "198.51.100.77:52000".parse().unwrap();
        let ipv6: SocketAddr = "[fd7a:115c:a1e0::1]:41000".parse().unwrap();

        // Attempt 0 (direct-only): keeps the TCP-interface address directly for ANY IP range.
        for addr in [overlay, vpn, public, ipv6] {
            assert_eq!(merge_candidates(Some(addr), vec![wan], true), vec![addr]);
        }

        // Attempts 1..: STUN external addresses first, plus local TCP-interface backup, deduplicated.
        assert_eq!(merge_candidates(Some(overlay), vec![wan], false), vec![wan, overlay]);
        assert_eq!(merge_candidates(Some(public), vec![public], false), vec![public]);
        assert_eq!(merge_candidates(Some(ipv6), vec![], false), vec![ipv6]);
    }

    #[test]
    fn direct_probe_and_session_open_without_stun_on_loopback() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        drop(listener);

        let srv = Listener::new(port, Opts::default()).unwrap();
        let relay = format!("127.0.0.1:{port}");

        // Direct probe should succeed rapidly on attempt 0 without STUN.
        let t0 = Instant::now();
        let rtt_us = probe(&relay).expect("loopback probe should succeed");
        assert!(rtt_us < 100_000, "unexpectedly high loopback rtt: {rtt_us} us");
        assert!(t0.elapsed() < Duration::from_secs(2), "attempt 0 should not wait for STUN");

        // Full QUIC session over Listener::accept + path::connect.
        let accept_thread = std::thread::spawn(move || srv.accept(Duration::from_secs(5)));
        let client = connect(&relay, Opts::default()).expect("loopback connect should succeed");
        let server = accept_thread.join().unwrap().expect("server should accept session");

        client.send(132, b"ping");
        let msg = server.recv(Duration::from_secs(5)).unwrap().unwrap();
        assert_eq!(msg.kind, 132);
        assert_eq!(msg.data, b"ping");
    }

    #[test]
    fn udp_for_attempt_binds_concrete_ip_on_direct_and_wildcard_on_fallback() {
        let l = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = l.local_addr().unwrap();
        let c = TcpStream::connect(addr).unwrap();
        let (s, _) = l.accept().unwrap();

        let u_direct = udp_for_attempt(&c, true).unwrap();
        assert_eq!(u_direct.local_addr().unwrap().ip(), std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST));
        let u_fallback = udp_for_attempt(&s, false).unwrap();
        assert!(u_fallback.local_addr().unwrap().ip().is_unspecified());
        assert_eq!(local_udp(&s, &u_fallback).unwrap().ip(), std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST));

        // Dual-stack: IPv6 TCP uses IPv6 on direct attempt 0, but still uses IPv4 wildcard on STUN fallback.
        if let Ok(l6) = TcpListener::bind("[::1]:0") {
            let a6 = l6.local_addr().unwrap();
            let c6 = TcpStream::connect(a6).unwrap();
            let (_s6, _) = l6.accept().unwrap();
            let u6_direct = udp_for_attempt(&c6, true).unwrap();
            assert!(u6_direct.local_addr().unwrap().is_ipv6());
            let u6_fallback = udp_for_attempt(&c6, false).unwrap();
            assert!(u6_fallback.local_addr().unwrap().is_ipv4());
            assert!(u6_fallback.local_addr().unwrap().ip().is_unspecified());
        }

        // IPv6 link-local peer candidates must adopt the sender's local scope_id, not the remote host's.
        let remote_ll = SocketAddr::V6(std::net::SocketAddrV6::new("fe80::1".parse().unwrap(), 9000, 0, 99));
        match resolve_peer_addr(7, remote_ll) {
            SocketAddr::V6(v6) => assert_eq!(v6.scope_id(), 7),
            other => panic!("expected IPv6 link-local, got {other:?}"),
        }
        let global_v6 = SocketAddr::V6(std::net::SocketAddrV6::new("fd7a::1".parse().unwrap(), 9000, 0, 0));
        assert_eq!(resolve_peer_addr(7, global_v6), global_v6);
    }
}
