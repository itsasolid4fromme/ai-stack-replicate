"""
title: Network & DNS Tools
author: ubusrv homelab
version: 1.0.2
license: MIT
description: Reverse DNS (single IPs and subnet sweeps, forward-confirmed), DNS record lookups, propagation checks, email DNS audit (MX/SPF/DKIM/DMARC/MTA-STS), RDAP whois, IP ASN info, DNS blocklist checks, TLS certificate and TCP port checks.
requirements: dnspython
"""

import asyncio
import ipaddress
import socket
import ssl
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

import dns.asyncresolver
import dns.exception
import dns.resolver
import dns.reversename
import httpx
from pydantic import BaseModel, Field

RESOLVER_ALIASES = {
    "google": "8.8.8.8",
    "cloudflare": "1.1.1.1",
    "quad9": "9.9.9.9",
    "opendns": "208.67.222.222",
}

PORT_NAMES = {
    20: "ftp-data", 21: "ftp", 22: "ssh", 23: "telnet", 25: "smtp", 53: "dns", 80: "http", 110: "pop3",
    123: "ntp", 135: "msrpc", 139: "netbios", 143: "imap", 389: "ldap", 443: "https", 445: "smb",
    465: "smtps", 587: "submission", 636: "ldaps", 853: "dns-over-tls", 993: "imaps", 995: "pop3s",
    1433: "mssql", 1723: "pptp", 3306: "mysql", 3389: "rdp", 5432: "postgres", 5900: "vnc",
    8080: "http-alt", 8443: "https-alt", 51820: "wireguard",
}


class Tools:
    class Valves(BaseModel):
        DEFAULT_RESOLVER: str = Field(
            default="",
            description="Resolver used when none is given: empty = ubusrv's system resolver (resolves LAN names); "
            "or an IP / alias (google, cloudflare, quad9, opendns).",
        )
        PUBLIC_RESOLVERS: str = Field(
            default="Google=8.8.8.8,Cloudflare=1.1.1.1,Quad9=9.9.9.9,OpenDNS=208.67.222.222",
            description="Resolvers compared by dns_propagation_check (Name=IP, comma separated).",
        )
        TIMEOUT: float = Field(default=4.0, description="Per-query timeout in seconds.")
        MAX_RANGE_HOSTS: int = Field(default=256, description="Largest subnet reverse_dns_range will sweep.")
        MAX_PORTS: int = Field(default=25, description="Most ports tcp_port_check will test in one call.")
        DKIM_SELECTORS: str = Field(
            default="selector1,selector2,google,default,k1,k2,k3,s1,s2,dkim,mail,smtp,mxvault,zoho,fm1,fm2,fm3,"
            "protonmail,protonmail2,protonmail3,everlytickey1,everlytickey2,scph0920,mandrill,sendgrid,smtpapi",
            description="DKIM selectors probed by email_dns_check (selector1/2 = Microsoft 365, google = Workspace).",
        )
        DNSBL_ZONES: str = Field(
            default="zen.spamhaus.org,bl.spamcop.net,b.barracudacentral.org,psbl.surriel.com,"
            "dnsbl-1.uceprotect.net,dnsbl.sorbs.net,cbl.abuseat.org,ix.dnsbl.manitu.net",
            description="DNS blocklists queried by dnsbl_check.",
        )

    def __init__(self):
        self.valves = self.Valves()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _clean_resolver(value: str) -> str:
        """Models often pass placeholders like '""', 'none' or 'default'; treat those as 'use the default'."""
        v = (value or "").strip().strip("\"'` ").strip()
        return "" if v.lower() in ("", "none", "null", "default", "auto", "any") else v

    def _resolver(self, resolver: str = "") -> dns.asyncresolver.Resolver:
        choice = (self._clean_resolver(resolver) or self._clean_resolver(self.valves.DEFAULT_RESOLVER)).lower()
        if choice in ("", "system", "local"):
            r = dns.asyncresolver.Resolver(configure=True)
        else:
            ip = RESOLVER_ALIASES.get(choice, choice)
            ipaddress.ip_address(ip)  # raises ValueError on garbage
            r = dns.asyncresolver.Resolver(configure=False)
            r.nameservers = [ip]
        r.lifetime = self.valves.TIMEOUT
        r.timeout = self.valves.TIMEOUT
        return r

    def _resolver_label(self, resolver: str = "") -> str:
        choice = self._clean_resolver(resolver) or self._clean_resolver(self.valves.DEFAULT_RESOLVER)
        if choice.lower() in ("", "system", "local"):
            return "system resolver (ubusrv)"
        return f"{choice} ({RESOLVER_ALIASES.get(choice.lower(), choice)})"

    @staticmethod
    async def _status(emitter, text: str, done: bool = False):
        if emitter:
            try:
                await emitter({"type": "status", "data": {"description": text, "done": done}})
            except Exception:
                pass

    @staticmethod
    def _err(e: Exception) -> str:
        if isinstance(e, dns.resolver.NXDOMAIN):
            return "NXDOMAIN (does not exist)"
        if isinstance(e, dns.resolver.NoAnswer):
            return "no record"
        if isinstance(e, dns.resolver.NoNameservers):
            return "SERVFAIL / no nameserver answered"
        if isinstance(e, dns.exception.Timeout):
            return "timeout"
        return f"{type(e).__name__}: {e}"

    async def _query(self, r, name: str, rdtype: str):
        """Return (list_of_text_values, ttl, error_or_None)."""
        try:
            ans = await r.resolve(name, rdtype, raise_on_no_answer=True)
            vals = []
            for rd in ans:
                if rdtype == "TXT":
                    vals.append(b"".join(rd.strings).decode("utf-8", "replace"))
                else:
                    vals.append(rd.to_text())
            return vals, ans.rrset.ttl, None
        except Exception as e:
            return [], None, self._err(e)

    async def _ptr(self, r, ip: str):
        try:
            ans = await r.resolve_address(ip)
            return [rd.to_text().rstrip(".") for rd in ans], None
        except Exception as e:
            return [], self._err(e)

    async def _forward_ips(self, r, name: str):
        ips = []
        for t in ("A", "AAAA"):
            vals, _, _ = await self._query(r, name, t)
            ips += vals
        return ips

    @staticmethod
    def _split(items: str):
        return [x.strip() for x in items.replace(";", ",").replace(" ", ",").split(",") if x.strip()]

    @staticmethod
    def _ip_flags(ip: str) -> str:
        a = ipaddress.ip_address(ip)
        flags = [n for n, v in (("private", a.is_private), ("loopback", a.is_loopback), ("link-local", a.is_link_local),
                                ("multicast", a.is_multicast), ("reserved", a.is_reserved)) if v]
        if getattr(a, "is_shared", False) or (a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10")):
            flags.append("CGNAT")
        return ", ".join(flags) if flags else "public"

    # ------------------------------------------------------------------ tools
    async def reverse_dns(
        self, ip_addresses: str, resolver: str = "", __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None
    ) -> str:
        """
        Reverse DNS (PTR) lookup for one or more IP addresses (IPv4 or IPv6), with a forward-confirmed reverse DNS
        (FCrDNS) check showing whether each PTR hostname resolves back to the same IP.
        :param ip_addresses: One or more IP addresses separated by commas or spaces, e.g. "8.8.8.8, 1.1.1.1".
        :param resolver: Optional DNS server: empty for the default, an IP, or google/cloudflare/quad9/opendns.
        :return: Markdown table of IP, PTR hostname(s) and FCrDNS result.
        """
        ips = self._split(ip_addresses)
        if not ips:
            return "No IP addresses given."
        try:
            r = self._resolver(resolver)
        except ValueError:
            return f"Invalid resolver: {resolver}"
        await self._status(__event_emitter__, f"Reverse lookup of {len(ips)} address(es)…")

        async def one(ip):
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                return f"| {ip} | invalid IP address | |"
            names, err = await self._ptr(r, ip)
            if err:
                return f"| {ip} | — ({err}) | |"
            checks = []
            for n in names:
                fwd = await self._forward_ips(r, n)
                checks.append("✅ resolves back" if ip in fwd else f"❌ resolves to {', '.join(fwd) or 'nothing'}")
            return f"| {ip} | {', '.join(names)} | {'; '.join(checks)} |"

        rows = await asyncio.gather(*(one(ip) for ip in ips))
        await self._status(__event_emitter__, "Reverse lookup done", True)
        return (f"Reverse DNS via {self._resolver_label(resolver)}\n\n| IP | PTR | Forward-confirmed (FCrDNS) |\n"
                "|---|---|---|\n" + "\n".join(rows))

    async def reverse_dns_range(
        self, cidr: str, resolver: str = "", only_found: bool = True,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Reverse DNS sweep of a whole subnet: PTR lookup for every address in a CIDR range (e.g. 10.10.1.0/24).
        :param cidr: Network in CIDR notation, e.g. "10.10.1.0/24" or "192.168.0.0/28". Limited to 256 addresses.
        :param resolver: Optional DNS server: empty for the default, an IP, or google/cloudflare/quad9/opendns.
        :param only_found: True to list only addresses that have a PTR record (default), False to list all.
        :return: Markdown table of addresses and their PTR hostnames.
        """
        try:
            net = ipaddress.ip_network(cidr.strip(), strict=False)
        except ValueError:
            return f"Invalid CIDR: {cidr}"
        if net.num_addresses > self.valves.MAX_RANGE_HOSTS:
            return (f"{net} has {net.num_addresses} addresses; the limit is {self.valves.MAX_RANGE_HOSTS}. "
                    "Split it into smaller ranges (e.g. /24 for IPv4).")
        try:
            r = self._resolver(resolver)
        except ValueError:
            return f"Invalid resolver: {resolver}"
        hosts = [str(h) for h in (net.hosts() if net.num_addresses > 2 else net)]
        await self._status(__event_emitter__, f"Reverse sweep of {net} ({len(hosts)} addresses)…")
        sem = asyncio.Semaphore(32)

        async def one(ip):
            async with sem:
                names, err = await self._ptr(r, ip)
                return ip, names, err

        results = await asyncio.gather(*(one(ip) for ip in hosts))
        found = [(ip, n) for ip, n, e in results if n]
        timeouts = sum(1 for _, n, e in results if e == "timeout")
        rows = [f"| {ip} | {', '.join(n)} |" for ip, n in found] if only_found else \
               [f"| {ip} | {', '.join(n) if n else '—'} |" for ip, n, _ in results]
        await self._status(__event_emitter__, f"Sweep done: {len(found)} PTR records", True)
        head = (f"Reverse DNS sweep of {net} via {self._resolver_label(resolver)}: {len(found)} of {len(hosts)} "
                f"addresses have PTR records" + (f" ({timeouts} timed out)" if timeouts else "") + ".\n\n")
        if not rows:
            return head + "No PTR records found."
        return head + "| IP | PTR |\n|---|---|\n" + "\n".join(rows)

    async def dns_lookup(
        self, name: str, record_types: str = "A,AAAA,CNAME,MX,NS,TXT,SOA", resolver: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Forward DNS lookup of a hostname or domain for one or more record types, with TTLs.
        :param name: Hostname or domain, e.g. "example.com" or "mail.example.com".
        :param record_types: Comma-separated record types: A, AAAA, CNAME, MX, NS, TXT, SOA, SRV, CAA, PTR, DS, DNSKEY, HTTPS, SVCB. Default A,AAAA,CNAME,MX,NS,TXT,SOA.
        :param resolver: Optional DNS server: empty for the default, an IP, or google/cloudflare/quad9/opendns.
        :return: Markdown list of records per type.
        """
        name = name.strip().rstrip(".")
        types = [t.upper() for t in self._split(record_types)] or ["A"]
        try:
            r = self._resolver(resolver)
        except ValueError:
            return f"Invalid resolver: {resolver}"
        await self._status(__event_emitter__, f"Looking up {', '.join(types)} for {name}…")
        results = await asyncio.gather(*(self._query(r, name, t) for t in types))
        out = [f"DNS records for **{name}** via {self._resolver_label(resolver)}:\n"]
        for t, (vals, ttl, err) in zip(types, results):
            if err:
                out.append(f"- **{t}**: {err}")
            else:
                out.append(f"- **{t}** (TTL {ttl}s): " + ("; ".join(f"`{v}`" for v in vals)))
        await self._status(__event_emitter__, "Lookup done", True)
        return "\n".join(out)

    async def dns_propagation_check(
        self, name: str, record_type: str = "A",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Check DNS propagation: compare the answer for a record across public resolvers (Google, Cloudflare, Quad9,
        OpenDNS), ubusrv's own resolver, and the domain's authoritative nameservers.
        :param name: Hostname or domain, e.g. "www.example.com".
        :param record_type: Record type to compare, e.g. A, AAAA, MX, TXT, CNAME, NS. Default A.
        :return: Markdown table of each resolver's answer and whether they all agree.
        """
        name, rdtype = name.strip().rstrip("."), record_type.strip().upper() or "A"
        servers = [("ubusrv (system)", "", False)]
        for item in self._split(self.valves.PUBLIC_RESOLVERS):
            if "=" in item:
                label, ip = item.split("=", 1)
                servers.append((label.strip(), ip.strip(), False))
        await self._status(__event_emitter__, f"Finding authoritative nameservers for {name}…")
        sysr = self._resolver("system")
        try:
            zone = (await dns.asyncresolver.zone_for_name(name, resolver=sysr)).to_text().rstrip(".")
            ns_names, _, _ = await self._query(sysr, zone, "NS")
            for ns in ns_names[:4]:
                ips, _, _ = await self._query(sysr, ns.rstrip("."), "A")
                if ips:
                    servers.append((f"authoritative {ns.rstrip('.')}", ips[0], True))
        except Exception as e:
            zone = f"(zone lookup failed: {self._err(e)})"
        await self._status(__event_emitter__, f"Querying {len(servers)} resolvers…")

        async def one(label, ip, auth):
            r = self._resolver(ip) if ip else sysr
            vals, ttl, err = await self._query(r, name, rdtype)
            is_cname = False
            if auth and err == "no record" and rdtype != "CNAME":
                # Authoritative servers don't recurse: an alias into another zone only returns the CNAME.
                cn, cttl, _ = await self._query(r, name, "CNAME")
                if cn:
                    vals, ttl, err, is_cname = [f"CNAME → {cn[0].rstrip('.')}"], cttl, None, True
            return label, ip, sorted(vals), ttl, err, auth, is_cname

        rows = await asyncio.gather(*(one(l, ip, a) for l, ip, a in servers))
        rec_answers = {tuple(v) for _, _, v, _, e, a, _ in rows if not a and not e}
        rec_errors = [l for l, _, _, _, e, a, _ in rows if not a and e]
        auth_answers = {tuple(v) for _, _, v, _, e, a, c in rows if a and not e and not c}
        if len(rec_answers) == 1 and not rec_errors:
            verdict = "✅ all recursive resolvers agree"
            if auth_answers and auth_answers != rec_answers:
                verdict += (" — ⚠️ but the authoritative servers now answer differently (a recent change: resolvers "
                            "still serve the cached old answer until its TTL expires)")
            elif auth_answers:
                verdict += " and match the authoritative servers"
        elif rec_errors and len(rec_answers) <= 1:
            verdict = f"⚠️ lookup failed on: {', '.join(rec_errors)}"
        else:
            verdict = "⚠️ recursive resolvers return different answers (change still propagating, or geo/split-horizon DNS)"
        lines = [f"Propagation of **{name} {rdtype}** (zone {zone}): {verdict}\n",
                 "| Resolver | Server | Answer | TTL |", "|---|---|---|---|"]
        for label, ip, vals, ttl, err, _, _ in rows:
            lines.append(f"| {label} | {ip or 'local'} | {err if err else '<br>'.join(vals)} | {ttl if ttl is not None else ''} |")
        lines.append("\nTTLs differ between resolvers because each caches independently; that is normal.")
        await self._status(__event_emitter__, "Propagation check done", True)
        return "\n".join(lines)

    async def _spf_lookups(self, r, domain: str, seen: set, depth: int = 0) -> int:
        """Count DNS-querying SPF mechanisms recursively (RFC 7208 limit is 10)."""
        if depth > 10 or domain in seen:
            return 0
        seen.add(domain)
        txts, _, _ = await self._query(r, domain, "TXT")
        spf = next((t for t in txts if t.lower().startswith("v=spf1")), None)
        if not spf:
            return 0
        count = 0
        for term in spf.split()[1:]:
            t = term.lstrip("+-~?").lower()
            if t.startswith(("include:", "redirect=")):
                count += 1
                target = t.split(":", 1)[1] if t.startswith("include:") else t.split("=", 1)[1]
                count += await self._spf_lookups(r, target, seen, depth + 1)
            elif t.startswith(("a", "mx", "ptr", "exists:")) and not t.startswith("all"):
                count += 1
        return count

    async def email_dns_check(
        self, domain: str, dkim_selectors: str = "", resolver: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Audit a domain's email DNS: MX records (with IPs and PTRs), SPF (including the 10-DNS-lookup limit), DMARC
        policy, DKIM selectors (Microsoft 365 selector1/selector2, Google, and other common ones), MTA-STS, TLS-RPT
        and BIMI. Flags common problems.
        :param domain: Email domain, e.g. "example.com".
        :param dkim_selectors: Optional extra DKIM selectors to probe, comma separated.
        :param resolver: Optional DNS server: empty for the default, an IP, or google/cloudflare/quad9/opendns.
        :return: Markdown report with findings and warnings.
        """
        domain = domain.strip().rstrip(".").lower()
        try:
            r = self._resolver(resolver)
        except ValueError:
            return f"Invalid resolver: {resolver}"
        out, warn = [f"## Email DNS for {domain} (via {self._resolver_label(resolver)})"], []
        await self._status(__event_emitter__, f"Checking MX for {domain}…")

        mx, _, err = await self._query(r, domain, "MX")
        out.append("\n**MX**")
        if err:
            out.append(f"- {err}")
            warn.append("No MX records: the domain cannot receive mail (unless an A record fallback is intended).")
        for rec in sorted(mx, key=lambda x: int(x.split()[0])):
            pref, host = rec.split()[0], rec.split()[1].rstrip(".")
            ips = await self._forward_ips(r, host)
            ptrs = []
            for ip in ips[:2]:
                names, _ = await self._ptr(r, ip)
                ptrs.append(f"{ip} → {', '.join(names) or 'no PTR'}")
            out.append(f"- {pref} {host} — " + ("; ".join(ptrs) if ptrs else "does not resolve"))
            if not ips:
                warn.append(f"MX host {host} does not resolve.")

        await self._status(__event_emitter__, "Checking SPF / DMARC…")
        txts, _, _ = await self._query(r, domain, "TXT")
        spfs = [t for t in txts if t.lower().startswith("v=spf1")]
        out.append("\n**SPF**")
        if not spfs:
            out.append("- none")
            warn.append("No SPF record.")
        else:
            for s in spfs:
                out.append(f"- `{s}`")
            if len(spfs) > 1:
                warn.append("Multiple SPF records (permerror): merge them into one.")
            policy = spfs[0].split()[-1].lower()
            if policy in ("+all", "all"):
                warn.append("SPF ends in +all: anyone may send as this domain.")
            elif policy == "?all":
                warn.append("SPF ends in ?all (neutral): offers no protection.")
            n = await self._spf_lookups(r, domain, set())
            out.append(f"- DNS lookups used: {n}/10")
            if n > 10:
                warn.append(f"SPF needs {n} DNS lookups (> 10 = permerror): flatten or remove includes.")

        dmarc, _, err = await self._query(r, f"_dmarc.{domain}", "TXT")
        dm = next((t for t in dmarc if t.lower().startswith("v=dmarc1")), None)
        out.append("\n**DMARC**")
        if not dm:
            out.append("- none")
            warn.append("No DMARC record (_dmarc). Start with p=none plus a rua= reporting address.")
        else:
            out.append(f"- `{dm}`")
            tags = {k.strip().lower(): v.strip() for k, _, v in (p.partition("=") for p in dm.split(";")) if k.strip()}
            p = tags.get("p", "").lower()
            if p == "none":
                warn.append("DMARC p=none: monitoring only, spoofed mail is not blocked.")
            if "rua" not in tags:
                warn.append("DMARC has no rua= address, so no aggregate reports are received.")

        await self._status(__event_emitter__, "Probing DKIM selectors…")
        selectors = list(dict.fromkeys(self._split(dkim_selectors) + self._split(self.valves.DKIM_SELECTORS)))

        async def dkim(sel):
            name = f"{sel}._domainkey.{domain}"
            cn, _, _ = await self._query(r, name, "CNAME")
            vals, _, err = await self._query(r, name, "TXT")
            return sel, cn, vals, err

        found = [x for x in await asyncio.gather(*(dkim(s) for s in selectors)) if x[1] or x[2]]
        out.append("\n**DKIM** (" + f"{len(selectors)} selectors probed)")
        if not found:
            out.append("- no common selector found (DKIM may still exist under a custom selector)")
        for sel, cn, vals, _ in found:
            key = next((v for v in vals if "p=" in v), "")
            detail = f"CNAME → {cn[0].rstrip('.')}" if cn else ""
            if key:
                pval = key.split("p=", 1)[1].split(";")[0].strip()
                detail += (" | " if detail else "") + ("key present" if pval else "⚠️ empty p= (revoked)")
            out.append(f"- `{sel}`: {detail or 'record present'}")
        if {"selector1", "selector2"} <= {s for s, *_ in found}:
            out.append("- (selector1 + selector2 = Microsoft 365 DKIM)")

        await self._status(__event_emitter__, "Checking MTA-STS / TLS-RPT / BIMI…")
        extras = [("MTA-STS", f"_mta-sts.{domain}"), ("TLS-RPT", f"_smtp._tls.{domain}"), ("BIMI", f"default._bimi.{domain}")]
        out.append("\n**Other**")
        for label, name in extras:
            vals, _, err = await self._query(r, name, "TXT")
            out.append(f"- {label}: " + (f"`{vals[0]}`" if vals else "none"))

        out.append("\n**Findings**")
        out += [f"- ⚠️ {w}" for w in warn] or ["- ✅ no problems found"]
        await self._status(__event_emitter__, "Email DNS check done", True)
        return "\n".join(out)

    async def whois_lookup(
        self, query: str, __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None
    ) -> str:
        """
        WHOIS / RDAP lookup for a domain (registrar, dates, nameservers, DNSSEC), an IP address (network owner, range,
        country, abuse contact) or an AS number (e.g. "AS15169").
        :param query: A domain ("example.com"), IP address ("8.8.8.8") or ASN ("AS15169").
        :return: Markdown summary of the registration data.
        """
        q = query.strip().rstrip(".")
        kind, candidates = "domain", []
        try:
            ipaddress.ip_address(q)
            kind, candidates = "ip", [q]
        except ValueError:
            if q.upper().startswith("AS") and q[2:].isdigit():
                kind, candidates = "autnum", [q[2:]]
            elif q.isdigit():
                kind, candidates = "autnum", [q]
            else:
                labels = q.lower().split(".")
                candidates = [".".join(labels[i:]) for i in range(0, max(1, len(labels) - 1))][:4]
        await self._status(__event_emitter__, f"RDAP lookup for {q}…")
        data, last_err = None, ""
        async with httpx.AsyncClient(follow_redirects=True, timeout=20,
                                     headers={"Accept": "application/rdap+json", "User-Agent": "owui-network-tools"}) as c:
            for cand in candidates:
                try:
                    resp = await c.get(f"https://rdap.org/{kind}/{cand}")
                    if resp.status_code == 200:
                        data, q = resp.json(), cand
                        break
                    last_err = f"HTTP {resp.status_code}"
                except Exception as e:
                    last_err = f"{type(e).__name__}: {e}"
        await self._status(__event_emitter__, "RDAP lookup done", True)
        if not data:
            return f"No RDAP data for {query} ({last_err}). The TLD may not support RDAP."

        def vcard_field(ent, field):
            for item in (ent.get("vcardArray") or [None, []])[1]:
                if item and item[0] == field:
                    return item[3] if isinstance(item[3], str) else " ".join(map(str, item[3]))
            return ""

        def entities(d, role, acc=None):
            acc = [] if acc is None else acc
            for e in d.get("entities", []) or []:
                if role in (e.get("roles") or []):
                    acc.append(e)
                entities(e, role, acc)
            return acc

        events = {e.get("eventAction"): (e.get("eventDate") or "")[:10] for e in data.get("events", []) or []}
        out = [f"## RDAP: {'AS' + q if kind == 'autnum' else q}"]
        if kind == "domain":
            reg = entities(data, "registrar")
            out += [f"- Registrar: {vcard_field(reg[0], 'fn') if reg else '?'}",
                    f"- Status: {', '.join(data.get('status', []) or []) or '?'}",
                    f"- Registered: {events.get('registration', '?')} | Updated: {events.get('last changed', '?')} | "
                    f"Expires: {events.get('expiration', '?')}",
                    f"- Nameservers: {', '.join(ns.get('ldhName', '').lower() for ns in data.get('nameservers', []) or []) or '?'}",
                    f"- DNSSEC: {'signed' if (data.get('secureDNS') or {}).get('delegationSigned') else 'not signed'}"]
            exp = events.get("expiration")
            if exp:
                try:
                    days = (datetime.fromisoformat(exp) - datetime.now()).days
                    out.append(f"- Days until expiry: {days}" + (" ⚠️" if days < 30 else ""))
                except ValueError:
                    pass
        elif kind == "ip":
            cidrs = [f"{c.get('v4prefix') or c.get('v6prefix')}/{c.get('length')}" for c in data.get("cidr0_cidrs", []) or []]
            reg = entities(data, "registrant")
            abuse = entities(data, "abuse")
            out += [f"- Network: {data.get('name', '?')} ({data.get('handle', '')})",
                    f"- Range: {data.get('startAddress', '?')} – {data.get('endAddress', '?')}" + (f" ({', '.join(cidrs)})" if cidrs else ""),
                    f"- Owner: {vcard_field(reg[0], 'fn') if reg else '?'}",
                    f"- Country: {data.get('country', '?')} | Type: {data.get('type', '?')}",
                    f"- Abuse contact: {vcard_field(abuse[0], 'email') if abuse else '?'}",
                    f"- Registered: {events.get('registration', '?')} | Updated: {events.get('last changed', '?')}"]
        else:
            reg = entities(data, "registrant")
            out += [f"- AS{data.get('startAutnum', q)}: {data.get('name', '?')} ({data.get('handle', '')})",
                    f"- Owner: {vcard_field(reg[0], 'fn') if reg else '?'}",
                    f"- Country: {data.get('country', '?')}",
                    f"- Registered: {events.get('registration', '?')} | Updated: {events.get('last changed', '?')}"]
        return "\n".join(out)

    async def ip_info(
        self, ip: str, __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None
    ) -> str:
        """
        Quick facts about an IP address: public/private/reserved type, reverse DNS, and the announcing ASN, BGP prefix,
        country and registry (from Team Cymru's DNS service).
        :param ip: IPv4 or IPv6 address, e.g. "1.1.1.1".
        :return: Markdown summary.
        """
        ip = ip.strip()
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return f"Invalid IP address: {ip}"
        await self._status(__event_emitter__, f"Looking up {ip}…")
        r = self._resolver("")
        names, err = await self._ptr(r, ip)
        out = [f"## {ip}", f"- Type: IPv{addr.version}, {self._ip_flags(ip)}",
               f"- Reverse DNS: {', '.join(names) if names else err}"]
        if self._ip_flags(ip) == "public":
            rev = dns.reversename.from_address(ip).to_text()
            base = rev.replace(".in-addr.arpa.", "").replace(".ip6.arpa.", "")
            zone = "origin.asn.cymru.com" if addr.version == 4 else "origin6.asn.cymru.com"
            txt, _, err = await self._query(r, f"{base}.{zone}", "TXT")
            if txt:
                asn, prefix, cc, registry, alloc = [p.strip() for p in (txt[0].split("|") + [""] * 5)[:5]]
                asname, _, _ = await self._query(r, f"AS{asn.split()[0]}.asn.cymru.com", "TXT")
                name = asname[0].split("|")[-1].strip() if asname else "?"
                out += [f"- ASN: AS{asn} ({name})", f"- BGP prefix: {prefix}", f"- Country: {cc} | Registry: {registry} | Allocated: {alloc}"]
            else:
                out.append(f"- ASN: not found ({err})")
        else:
            out.append("- (not globally routed, so no ASN)")
        await self._status(__event_emitter__, "Done", True)
        return "\n".join(out)

    async def dnsbl_check(
        self, ip_or_host: str, __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None
    ) -> str:
        """
        Check whether an IPv4 address (or a mail server hostname) is listed on common email DNS blocklists
        (Spamhaus ZEN, SpamCop, Barracuda, UCEPROTECT, SORBS, PSBL, ...).
        :param ip_or_host: IPv4 address or hostname of a mail server, e.g. "203.0.113.5" or "mail.example.com".
        :return: Markdown table of listed / not listed per blocklist.
        """
        target = ip_or_host.strip()
        r = self._resolver("")
        try:
            ipaddress.IPv4Address(target)
            ips = [target]
        except ValueError:
            ips, _, err = await self._query(r, target, "A")
            if not ips:
                return f"{target} has no IPv4 address ({err})."
        ip = ips[0]
        if self._ip_flags(ip) != "public":
            return f"{ip} is {self._ip_flags(ip)}; blocklists only cover public addresses."
        zones = self._split(self.valves.DNSBL_ZONES)
        await self._status(__event_emitter__, f"Checking {ip} against {len(zones)} blocklists…")
        rev = ".".join(reversed(ip.split(".")))

        async def one(zone):
            vals, _, err = await self._query(r, f"{rev}.{zone}", "A")
            if not vals:
                return zone, "✅ not listed" if err in ("NXDOMAIN (does not exist)", "no record") else f"? {err}"
            if any(v.startswith("127.255.255.") for v in vals):
                return zone, "? query refused (blocklist rejects this resolver; result unknown)"
            txt, _, _ = await self._query(r, f"{rev}.{zone}", "TXT")
            return zone, f"❌ LISTED ({', '.join(vals)})" + (f" — {txt[0][:120]}" if txt else "")

        rows = await asyncio.gather(*(one(z) for z in zones))
        listed = sum(1 for _, s in rows if s.startswith("❌"))
        await self._status(__event_emitter__, "Blocklist check done", True)
        return (f"Blocklist check for **{ip}**" + (f" ({target})" if target != ip else "") + f": listed on {listed} of {len(zones)}\n\n"
                "| Blocklist | Result |\n|---|---|\n" + "\n".join(f"| {z} | {s} |" for z, s in rows))

    async def tls_certificate_check(
        self, host: str, port: int = 443, __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None
    ) -> str:
        """
        Inspect the TLS certificate a server presents: subject, SANs, issuer, validity dates, days until expiry,
        whether the chain is trusted and matches the hostname, plus TLS version and cipher.
        :param host: Hostname or IP, e.g. "example.com".
        :param port: TLS port, default 443 (use 993 for IMAPS, 465 for SMTPS, 8443, ...).
        :return: Markdown summary of the certificate.
        """
        from cryptography import x509

        host = host.strip()
        await self._status(__event_emitter__, f"Connecting to {host}:{port}…")
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=ctx, server_hostname=host), self.valves.TIMEOUT * 2)
        except Exception as e:
            return f"Could not complete a TLS handshake with {host}:{port}: {type(e).__name__}: {e}"
        sobj = writer.get_extra_info("ssl_object")
        der, version, cipher = sobj.getpeercert(binary_form=True), sobj.version(), sobj.cipher()
        peer = writer.get_extra_info("peername")
        writer.close()
        cert = x509.load_der_x509_certificate(der)
        try:
            sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        except x509.ExtensionNotFound:
            sans = []
        nb, na = cert.not_valid_before_utc, cert.not_valid_after_utc
        days = (na - datetime.now(timezone.utc)).days
        verify = "✅ trusted chain, hostname matches"
        try:
            vctx = ssl.create_default_context()
            _, w2 = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=vctx, server_hostname=host), self.valves.TIMEOUT * 2)
            w2.close()
        except ssl.SSLCertVerificationError as e:
            verify = f"❌ {e.verify_message or e.reason}"
        except Exception as e:
            verify = f"? could not verify ({type(e).__name__})"
        await self._status(__event_emitter__, "TLS check done", True)
        return "\n".join([
            f"## TLS certificate for {host}:{port}" + (f" ({peer[0]})" if peer else ""),
            f"- Subject: {cert.subject.rfc4514_string()}",
            f"- SANs: {', '.join(sans[:20]) + (' …' if len(sans) > 20 else '') if sans else 'none'}",
            f"- Issuer: {cert.issuer.rfc4514_string()}",
            f"- Valid: {nb:%Y-%m-%d} → {na:%Y-%m-%d} ({days} days left" + (", ⚠️ expiring soon" if 0 <= days < 21 else ", ❌ EXPIRED" if days < 0 else "") + ")",
            f"- Verification: {verify}",
            f"- Protocol: {version} | Cipher: {cipher[0] if cipher else '?'}",
            f"- Serial: {cert.serial_number:x} | Signature: {cert.signature_hash_algorithm.name if cert.signature_hash_algorithm else '?'}",
        ])

    async def tcp_port_check(
        self, host: str, ports: str = "22,25,53,80,443,587,993,3389",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Test TCP connectivity from ubusrv to a host: reports each port as open, closed (refused) or filtered (no reply).
        :param host: Hostname or IP address to test, e.g. "mail.example.com" or "10.10.1.1".
        :param ports: Comma-separated ports or ranges, e.g. "22,80,443" or "8000-8010". Max 25 ports per call.
        :return: Markdown table of port states.
        """
        host = host.strip()
        plist = []
        for item in self._split(ports):
            if "-" in item:
                a, b = item.split("-", 1)
                plist += list(range(int(a), int(b) + 1))
            elif item.isdigit():
                plist.append(int(item))
        plist = [p for p in dict.fromkeys(plist) if 0 < p < 65536]
        if not plist:
            return "No valid ports given."
        if len(plist) > self.valves.MAX_PORTS:
            return f"{len(plist)} ports requested; the limit is {self.valves.MAX_PORTS} per call."
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
            ip = infos[0][4][0]
        except Exception as e:
            return f"Cannot resolve {host}: {e}"
        await self._status(__event_emitter__, f"Testing {len(plist)} TCP ports on {host}…")

        async def one(p):
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(ip, p), self.valves.TIMEOUT)
                w.close()
                return p, "✅ open"
            except ConnectionRefusedError:
                return p, "closed (refused)"
            except asyncio.TimeoutError:
                return p, "filtered (no reply)"
            except OSError as e:
                return p, f"error: {e.strerror or e}"

        rows = await asyncio.gather(*(one(p) for p in plist))
        await self._status(__event_emitter__, "Port check done", True)
        return (f"TCP ports on **{host}** ({ip}), tested from ubusrv:\n\n| Port | Service | State |\n|---|---|---|\n"
                + "\n".join(f"| {p} | {PORT_NAMES.get(p, '')} | {s} |" for p, s in rows))
