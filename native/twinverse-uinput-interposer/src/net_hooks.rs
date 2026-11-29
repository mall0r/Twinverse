//! Socket interposition hooks for shared-network Steam Remote Play discovery.
//!
//! When Twinverse instances share the host network (`ISOLATE_NETWORK=false`),
//! Steam's `CRemoteClientManager` binds UDP port `27036` without `SO_REUSEADDR`.
//! Only the first Steam process succeeds; every subsequent instance logs
//! `Couldn't bind to broadcast port 27036, RemoteClientManager disabled` and
//! loses both LAN discovery and Steam Relay Remote Play.
//!
//! When `TWINVERSE_SHARE_REMOTE_PLAY_PORT=1` is set:
//! 1. Before binding a `SOCK_DGRAM` IPv4/IPv6 socket to port `27036`, we set
//!    `SO_REUSEADDR=1` so all Twinverse instances share UDP `27036` and each
//!    receives a copy of incoming LAN discovery broadcasts (while Steam already
//!    auto-increments its TCP listener `27036 -> 27037 -> 27038`).
//! 2. If `real_bind` still fails with `EADDRINUSE` (e.g. an un-interposed host
//!    Steam client already owns UDP `27036` exclusively), we retry with port
//!    `0` so `CRemoteClientManager` stays enabled for outbound LAN broadcasts
//!    and indirect/Relay connections instead of disabling itself.

use core::ffi::{c_int, c_void};
use core::mem::size_of;
use core::ptr;

use twinverse_uinput_proto::STEAM_REMOTE_PLAY_PORT;

use crate::ffi::{
    debug_log_bytes, get_errno, getsockopt, real_bind, set_errno, setsockopt,
    share_remote_play_port_enabled, socklen_t, SockaddrIn, SockaddrIn6, AF_INET, AF_INET6,
    EADDRINUSE, ENOSYS, SOCK_DGRAM, SOL_SOCKET, SO_REUSEADDR, SO_TYPE,
};

#[derive(Clone, Copy)]
enum RemotePlayBindTarget {
    Ipv4(SockaddrIn),
    Ipv6(SockaddrIn6),
}

/// Inspect `(addr, addrlen)` and return the parsed address if it targets
/// Steam's Remote Play discovery port (`27036`) on IPv4 or IPv6.
unsafe fn parse_remote_play_target(
    addr: *const c_void,
    addrlen: socklen_t,
) -> Option<RemotePlayBindTarget> {
    if addr.is_null() || (addrlen as usize) < size_of::<u16>() {
        return None;
    }
    let family = ptr::read_unaligned(addr as *const u16) as c_int;
    match family {
        AF_INET if (addrlen as usize) >= size_of::<SockaddrIn>() => {
            let sin = ptr::read_unaligned(addr as *const SockaddrIn);
            if u16::from_be(sin.sin_port) == STEAM_REMOTE_PLAY_PORT {
                Some(RemotePlayBindTarget::Ipv4(sin))
            } else {
                None
            }
        }
        AF_INET6 if (addrlen as usize) >= size_of::<SockaddrIn6>() => {
            let sin6 = ptr::read_unaligned(addr as *const SockaddrIn6);
            if u16::from_be(sin6.sin6_port) == STEAM_REMOTE_PLAY_PORT {
                Some(RemotePlayBindTarget::Ipv6(sin6))
            } else {
                None
            }
        }
        _ => None,
    }
}

unsafe fn is_udp_socket(sockfd: c_int) -> bool {
    let saved = get_errno();
    let mut sock_type: c_int = 0;
    let mut optlen = size_of::<c_int>() as socklen_t;
    let ok = getsockopt(
        sockfd,
        SOL_SOCKET,
        SO_TYPE,
        (&mut sock_type as *mut c_int) as *mut c_void,
        &mut optlen,
    ) == 0;
    set_errno(saved);
    ok && sock_type == SOCK_DGRAM
}

#[no_mangle]
pub unsafe extern "C" fn bind(
    sockfd: c_int,
    addr: *const c_void,
    addrlen: socklen_t,
) -> c_int {
    let Some(real) = real_bind() else {
        set_errno(ENOSYS);
        return -1;
    };

    if !share_remote_play_port_enabled() {
        return real(sockfd, addr, addrlen);
    }

    let Some(target) = parse_remote_play_target(addr, addrlen) else {
        return real(sockfd, addr, addrlen);
    };

    if !is_udp_socket(sockfd) {
        return real(sockfd, addr, addrlen);
    }

    let saved = get_errno();
    let one: c_int = 1;
    let _ = setsockopt(
        sockfd,
        SOL_SOCKET,
        SO_REUSEADDR,
        (&one as *const c_int) as *const c_void,
        size_of::<c_int>() as socklen_t,
    );
    set_errno(saved);

    let rc = real(sockfd, addr, addrlen);
    if rc == 0 {
        debug_log_bytes(b"[twinverse_uinput] shared UDP 27036 bind via SO_REUSEADDR\n");
        return 0;
    }

    if get_errno() != EADDRINUSE {
        return rc;
    }

    // Port 27036 is already held without SO_REUSEADDR (typically by a host Steam
    // client outside Twinverse). Binding an ephemeral port keeps Steam's
    // RemoteClientManager active for outbound LAN broadcasts and Relay streaming.
    let fb_rc = match target {
        RemotePlayBindTarget::Ipv4(mut sin) => {
            sin.sin_port = 0;
            real(
                sockfd,
                (&sin as *const SockaddrIn) as *const c_void,
                size_of::<SockaddrIn>() as socklen_t,
            )
        }
        RemotePlayBindTarget::Ipv6(mut sin6) => {
            sin6.sin6_port = 0;
            real(
                sockfd,
                (&sin6 as *const SockaddrIn6) as *const c_void,
                size_of::<SockaddrIn6>() as socklen_t,
            )
        }
    };

    if fb_rc == 0 {
        debug_log_bytes(
            b"[twinverse_uinput] UDP 27036 exclusively held; bound ephemeral fallback port\n",
        );
        set_errno(saved);
        return 0;
    }

    set_errno(EADDRINUSE);
    -1
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_remote_play_target_matches_ipv4_and_ipv6_port_27036() {
        let sin_match = SockaddrIn {
            sin_family: AF_INET as u16,
            sin_port: STEAM_REMOTE_PLAY_PORT.to_be(),
            sin_addr: [0, 0, 0, 0],
            sin_zero: [0; 8],
        };
        let parsed = unsafe {
            parse_remote_play_target(
                (&sin_match as *const SockaddrIn) as *const c_void,
                size_of::<SockaddrIn>() as socklen_t,
            )
        };
        assert!(matches!(parsed, Some(RemotePlayBindTarget::Ipv4(_))));

        let sin_other = SockaddrIn {
            sin_family: AF_INET as u16,
            sin_port: 27037u16.to_be(),
            sin_addr: [0, 0, 0, 0],
            sin_zero: [0; 8],
        };
        let parsed_other = unsafe {
            parse_remote_play_target(
                (&sin_other as *const SockaddrIn) as *const c_void,
                size_of::<SockaddrIn>() as socklen_t,
            )
        };
        assert!(parsed_other.is_none());

        let sin6_match = SockaddrIn6 {
            sin6_family: AF_INET6 as u16,
            sin6_port: STEAM_REMOTE_PLAY_PORT.to_be(),
            sin6_flowinfo: 0,
            sin6_addr: [0; 16],
            sin6_scope_id: 0,
        };
        let parsed6 = unsafe {
            parse_remote_play_target(
                (&sin6_match as *const SockaddrIn6) as *const c_void,
                size_of::<SockaddrIn6>() as socklen_t,
            )
        };
        assert!(matches!(parsed6, Some(RemotePlayBindTarget::Ipv6(_))));

        // Truncated addrlen or null pointer must be ignored safely.
        assert!(unsafe { parse_remote_play_target(ptr::null(), 16) }.is_none());
        let truncated = unsafe {
            parse_remote_play_target((&sin6_match as *const SockaddrIn6) as *const c_void, 16)
        };
        assert!(truncated.is_none());
    }
}
