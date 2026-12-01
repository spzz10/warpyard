"""Transactional email via Resend. Deliberately best-effort: if no token is configured or the
API call fails, we log and return False rather than raising — the invite link is always shown
in the UI as a fallback, so email is a convenience, never a hard dependency of any request."""

import html
import logging

import httpx

from app.config import get_settings

log = logging.getLogger("warpyard.mail")
RESEND_URL = "https://api.resend.com/emails"


def send_email(to: str, subject: str, html: str, text: str | None = None) -> bool:
    s = get_settings()
    if not s.WARPYARD_RESEND_TOKEN:
        log.info("email disabled (no WARPYARD_RESEND_TOKEN); would have sent %r to %s", subject, to)
        return False
    payload = {"from": s.MAIL_FROM, "to": [to], "subject": subject, "html": html}
    if text:
        payload["text"] = text
    try:
        r = httpx.post(
            RESEND_URL,
            json=payload,
            headers={"Authorization": f"Bearer {s.WARPYARD_RESEND_TOKEN}"},
            timeout=10,
        )
        if r.status_code >= 300:
            log.warning("resend send failed (%s): %s", r.status_code, r.text[:300])
            return False
        return True
    except httpx.HTTPError as e:
        log.warning("resend request error: %s", e)
        return False


def _invite_html(join_url: str, note: str | None) -> str:
    note = html.escape(note or "")  # member-supplied — never raw in HTML
    intro = f"You've been invited to <b>Warpyard</b>{f' — {note}' if note else ''}."
    base_domain = get_settings().BASE_DOMAIN
    return f"""\
<div style="margin:0;padding:24px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1d23">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #e7e9ee;border-radius:14px;overflow:hidden">
    <div style="padding:24px 28px 8px">
      <div style="display:inline-block;width:26px;height:26px;border-radius:7px;background:#6a7dff;vertical-align:middle"></div>
      <span style="font-size:17px;font-weight:650;letter-spacing:-.02em;vertical-align:middle;margin-left:8px">Warpyard</span>
    </div>
    <div style="padding:8px 28px 28px">
      <h1 style="font-size:20px;font-weight:600;margin:14px 0 6px">You're invited</h1>
      <p style="font-size:14px;line-height:1.6;color:#4a5160;margin:0 0 20px">{intro} Spin up your own
        cloud servers with a public <span style="font-family:ui-monospace,Menlo,monospace;color:#1a1d23">.{base_domain}</span>
        address in about a minute.</p>
      <a href="{join_url}" style="display:inline-block;background:#6a7dff;color:#ffffff;text-decoration:none;
        font-weight:600;font-size:14px;padding:11px 20px;border-radius:9px">Accept your invite</a>
      <p style="font-size:12px;line-height:1.6;color:#8a92a1;margin:20px 0 0">Or paste this link into your browser:<br>
        <a href="{join_url}" style="color:#6a7dff;word-break:break-all">{join_url}</a></p>
      <p style="font-size:12px;color:#a6adba;margin:16px 0 0">This invite can be used once. If you weren't expecting it, you can ignore this email.</p>
    </div>
  </div>
</div>"""


def send_invite(to: str, join_url: str, note: str | None = None) -> bool:
    text = (
        f"You've been invited to Warpyard{f' — {note}' if note else ''}.\n\n"
        f"Accept your invite:\n{join_url}\n\nThis invite can be used once."
    )
    return send_email(to, "Your Warpyard invite", _invite_html(join_url, note), text=text)


def send_invite_request_notice(to: str, requester: str, message: str | None) -> bool:
    """Heads-up to an admin that someone asked for an invite via the public form.
    Requester email + message are untrusted input — escape them."""
    who = html.escape(requester)
    msg = html.escape(message or "")
    invites_url = get_settings().PUBLIC_URL.rstrip("/") + "/invites"
    text = f"{requester} requested a Warpyard invite."
    if message:
        text += f'\n\nTheir note: "{message}"'
    text += f"\n\nApprove or dismiss it: {invites_url}"
    body = f"""\
<div style="margin:0;padding:24px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1d23">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #e7e9ee;border-radius:14px;overflow:hidden">
    <div style="padding:24px 28px 8px">
      <div style="display:inline-block;width:26px;height:26px;border-radius:7px;background:#6a7dff;vertical-align:middle"></div>
      <span style="font-size:17px;font-weight:650;letter-spacing:-.02em;vertical-align:middle;margin-left:8px">Warpyard</span>
    </div>
    <div style="padding:8px 28px 28px">
      <h1 style="font-size:20px;font-weight:600;margin:14px 0 6px">Invite request</h1>
      <p style="font-size:14px;line-height:1.6;color:#4a5160;margin:0 0 6px"><b>{who}</b> wants a Warpyard account.</p>
      {f'<p style="font-size:13px;line-height:1.6;color:#4a5160;margin:0 0 14px">&ldquo;{msg}&rdquo;</p>' if msg else ""}
      <a href="{invites_url}" style="display:inline-block;background:#6a7dff;color:#ffffff;text-decoration:none;
        font-weight:600;font-size:14px;padding:11px 20px;border-radius:9px">Review on the Invites page</a>
    </div>
  </div>
</div>"""
    return send_email(to, f"Invite request from {requester}", body, text=text)


def _reset_html(reset_url: str) -> str:
    return f"""\
<div style="margin:0;padding:24px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1d23">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #e7e9ee;border-radius:14px;overflow:hidden">
    <div style="padding:24px 28px 8px">
      <div style="display:inline-block;width:26px;height:26px;border-radius:7px;background:#6a7dff;vertical-align:middle"></div>
      <span style="font-size:17px;font-weight:650;letter-spacing:-.02em;vertical-align:middle;margin-left:8px">Warpyard</span>
    </div>
    <div style="padding:8px 28px 28px">
      <h1 style="font-size:20px;font-weight:600;margin:14px 0 6px">Reset your password</h1>
      <p style="font-size:14px;line-height:1.6;color:#4a5160;margin:0 0 20px">Click below to choose a new password.
        This link works once and expires in an hour.</p>
      <a href="{reset_url}" style="display:inline-block;background:#6a7dff;color:#ffffff;text-decoration:none;
        font-weight:600;font-size:14px;padding:11px 20px;border-radius:9px">Reset password</a>
      <p style="font-size:12px;line-height:1.6;color:#8a92a1;margin:20px 0 0">Or paste this link into your browser:<br>
        <a href="{reset_url}" style="color:#6a7dff;word-break:break-all">{reset_url}</a></p>
      <p style="font-size:12px;color:#a6adba;margin:16px 0 0">Didn't ask for this? You can safely ignore this email — your password won't change.</p>
    </div>
  </div>
</div>"""


def send_lifecycle_notice(
    to: str,
    verb: str,
    label: str,
    *,
    instance_id: int,
    vmid: int | None,
    owner: str,
    virt: str = "qemu",
    ip: str | None = None,
    hostname: str | None = None,
) -> bool:
    """Admin ops notice: a guest was created or destroyed on the hypervisor, whichever
    path asked for it (dashboard, API, concierge, lease reaper). Terse on purpose."""
    kind = "ct" if virt == "lxc" else "vm"
    rows = [("Server", f"#{instance_id} {label}"), ("Guest", f"{kind} {vmid}" if vmid else kind), ("Owner", owner)]
    if ip:
        rows.append(("IP", ip))
    if hostname:
        rows.append(("Hostname", hostname))
    text = f"Warpyard {verb}: {label}\n\n" + "\n".join(f"{k}: {v}" for k, v in rows)
    row_html = "".join(
        f'<tr><td style="padding:3px 14px 3px 0;color:#8a92a1">{k}</td>'
        f'<td style="padding:3px 0;font-family:ui-monospace,Menlo,monospace">{html.escape(str(v))}</td></tr>'
        for k, v in rows
    )
    label = html.escape(label)
    body = f"""\
<div style="margin:0;padding:24px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1d23">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #e7e9ee;border-radius:14px;overflow:hidden">
    <div style="padding:24px 28px 8px">
      <div style="display:inline-block;width:26px;height:26px;border-radius:7px;background:#6a7dff;vertical-align:middle"></div>
      <span style="font-size:17px;font-weight:650;letter-spacing:-.02em;vertical-align:middle;margin-left:8px">Warpyard</span>
    </div>
    <div style="padding:8px 28px 28px">
      <h1 style="font-size:18px;font-weight:600;margin:14px 0 10px">Server {verb}: {label}</h1>
      <table style="font-size:13px;line-height:1.6;color:#1a1d23;border-collapse:collapse">{row_html}</table>
      <p style="font-size:12px;color:#a6adba;margin:18px 0 0">You get these because you're a Warpyard admin.</p>
    </div>
  </div>
</div>"""
    return send_email(to, f"[Warpyard] {verb}: {label} ({kind} {vmid})", body, text=text)


def send_password_reset(to: str, reset_url: str) -> bool:
    text = f"Reset your Warpyard password (link works once, expires in 1 hour):\n{reset_url}\n\nDidn't ask for this? Ignore this email."
    return send_email(to, "Reset your Warpyard password", _reset_html(reset_url), text=text)


def _notice_html(title: str, paragraphs: list[str], button: tuple[str, str] | None = None) -> str:
    """Branded frame for a short account notice. Paragraphs are already-safe strings (ours,
    never user input); `button` = (label, url)."""
    body = "".join(
        f'<p style="font-size:14px;line-height:1.6;color:#4a5160;margin:0 0 14px">{p}</p>' for p in paragraphs
    )
    cta = (
        f"""<a href="{button[1]}" style="display:inline-block;background:#6a7dff;color:#ffffff;text-decoration:none;
        font-weight:600;font-size:14px;padding:11px 20px;border-radius:9px;margin-top:6px">{button[0]}</a>"""
        if button
        else ""
    )
    return f"""\
<div style="margin:0;padding:24px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1d23">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #e7e9ee;border-radius:14px;overflow:hidden">
    <div style="padding:24px 28px 8px">
      <div style="display:inline-block;width:26px;height:26px;border-radius:7px;background:#6a7dff;vertical-align:middle"></div>
      <span style="font-size:17px;font-weight:650;letter-spacing:-.02em;vertical-align:middle;margin-left:8px">Warpyard</span>
    </div>
    <div style="padding:8px 28px 28px">
      <h1 style="font-size:20px;font-weight:600;margin:14px 0 10px">{title}</h1>
      {body}
      {cta}
    </div>
  </div>
</div>"""


def send_maintenance_notice(to: str, starts_at, ends_at, message: str) -> bool:
    """Advance notice of a scheduled maintenance window, to every member."""
    when = f"{starts_at:%A %d %B, %H:%M} to {ends_at:%H:%M} UTC"
    note = html.escape((message or "").strip())
    paragraphs = [
        f"Warpyard has maintenance scheduled for <b>{when}</b>.",
        "Your servers may restart or be unreachable for part of that time. Anything that was running comes "
        'back by itself afterwards, and you won\'t get "server stopped" alerts for it. Changes in the '
        "dashboard, API and MCP are paused until it is over.",
    ]
    if note:
        paragraphs.insert(1, note)
    text = f"Warpyard maintenance: {when}. {message or ''}".strip()
    return send_email(
        to,
        f"Warpyard maintenance: {starts_at:%a %d %b, %H:%M} UTC",
        _notice_html("Scheduled maintenance", paragraphs),
        text=text,
    )


def send_maintenance_report(to: str, report: dict) -> bool:
    """The post-check tally, to admins, when a window ends."""
    restarted = ", ".join(html.escape(x) for x in report.get("restarted") or []) or "none"
    if report.get("unreachable"):
        lead = "The window ended but the hypervisor never answered, so no server was checked. Look at the host."
    else:
        lead = (
            f"{report.get('running', 0)} of {report.get('expected', 0)} servers that were running before the "
            f"window were already back. Started again by the post-check: <b>{restarted}</b>."
        )
    paragraphs = [lead]
    if report.get("skipped"):
        paragraphs.append(
            "Not checked (changed or destroyed meanwhile): "
            + ", ".join(html.escape(x) for x in report["skipped"])
            + "."
        )
    base = get_settings().PUBLIC_URL.rstrip("/")
    return send_email(
        to,
        "Warpyard maintenance finished",
        _notice_html("Maintenance finished", paragraphs, ("Open Members", f"{base}/people")),
        text=lead,
    )


def send_lockout_notice(to: str, minutes: int) -> bool:
    """The account owner, once per lock (app/lockout.py). Neutral: a lock is usually a typo
    streak or a forgotten password, occasionally someone else guessing."""
    base = get_settings().PUBLIC_URL.rstrip("/")
    lead = (
        f"Sign-in to your Warpyard account was locked for {minutes} minutes after repeated failed attempts. "
        "If this wasn't you, change your password."
    )
    text = f"{lead}\n\nChange your password: {base}/reset"
    return send_email(
        to,
        "Sign-in to your Warpyard account was locked",
        _notice_html(
            "Sign-in locked",
            [lead, "No action is needed if it was you — the lock clears on its own."],
            ("Change password", f"{base}/reset"),
        ),
        text=text,
    )


def send_2fa_reset_notice(to: str) -> bool:
    """An admin cleared the account's two-factor setup (lockout recovery)."""
    base = get_settings().PUBLIC_URL.rstrip("/")
    lead = (
        "Two-factor authentication was turned off on your Warpyard account by an administrator. "
        "Your password alone now signs you in. You can set two-factor up again under Account → Security."
    )
    text = f"{lead}\n\nAccount: {base}/account#security"
    return send_email(
        to,
        "Two-factor authentication was reset on your Warpyard account",
        _notice_html("Two-factor reset", [lead], ("Open your account", f"{base}/account#security")),
        text=text,
    )


# kind -> (subject template, lead paragraph template)
_ALERTS = {
    "stopped": (
        "Your server '{label}' stopped unexpectedly",
        "<b>{label}</b> ({hostname}) was running and has powered off, and it wasn't through the dashboard. You can power it on again from your dashboard.",
    ),
    "sleeping": (
        "Your server '{label}' went to sleep",
        "<b>{label}</b> ({hostname}) has been idle for a while, so auto-sleep powered it off. The next visit to {hostname} wakes it up again (about a minute), or you can power it on from your dashboard. Turn auto-sleep off on the server page if you'd rather it stayed up.",
    ),
    "error": (
        "Your server '{label}' hit an error",
        "<b>{label}</b> ({hostname}) ran into a problem the platform couldn't recover from automatically. Check the server page — a reboot or rebuild usually clears it.",
    ),
    "disk-full": (
        "A disk on your server '{label}' is almost full",
        "<b>{label}</b> ({hostname}) is running out of disk space. A full disk stops databases, logins and updates from working, so free some space or move to a plan with a larger disk. You'll get this notice once; it re-arms after the disk is back under 85%.",
    ),
}


OWNER_FOOTER = "You get these alerts because you own this server on Warpyard."


def _alert_html(label: str, hostname: str, lead: str, detail: str, server_url: str, footer: str = OWNER_FOOTER) -> str:
    detail_block = (
        f"""<p style="font-size:12px;line-height:1.6;color:#4a5160;background:#f4f5f7;border:1px solid #e7e9ee;
        border-radius:9px;padding:10px 14px;font-family:ui-monospace,Menlo,monospace;word-break:break-word;margin:0 0 20px">{detail}</p>"""
        if detail
        else ""
    )
    return f"""\
<div style="margin:0;padding:24px;background:#f4f5f7;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1a1d23">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #e7e9ee;border-radius:14px;overflow:hidden">
    <div style="padding:24px 28px 8px">
      <div style="display:inline-block;width:26px;height:26px;border-radius:7px;background:#6a7dff;vertical-align:middle"></div>
      <span style="font-size:17px;font-weight:650;letter-spacing:-.02em;vertical-align:middle;margin-left:8px">Warpyard</span>
    </div>
    <div style="padding:8px 28px 28px">
      <h1 style="font-size:20px;font-weight:600;margin:14px 0 6px">Heads up about {label}</h1>
      <p style="font-size:14px;line-height:1.6;color:#4a5160;margin:0 0 20px">{lead}</p>
      {detail_block}
      <a href="{server_url}" style="display:inline-block;background:#6a7dff;color:#ffffff;text-decoration:none;
        font-weight:600;font-size:14px;padding:11px 20px;border-radius:9px">Open the server page</a>
      <p style="font-size:12px;color:#a6adba;margin:20px 0 0">{footer}</p>
    </div>
  </div>
</div>"""


def send_server_alert(
    to: str, label: str, hostname: str, kind: str, detail: str = "", server_id: int | None = None
) -> bool:
    """Owner alert about a server (kind: 'stopped' | 'sleeping' | 'error' | 'disk-full'). Same best-effort
    semantics as every other mail — never raises, returns False when not sent."""
    # dev/system accounts live on the platform's own domain and nobody reads that
    # mailbox — don't burn email sends on them
    if to.lower().endswith("@" + get_settings().BASE_DOMAIN.lower()):
        return False
    from app import maintenance  # late: maintenance imports this module

    if maintenance.is_active():
        return False  # the window was announced; a host reboot is not news per server
    if kind not in _ALERTS:
        log.warning("unknown server alert kind %r", kind)
        return False
    subject_tpl, lead_tpl = _ALERTS[kind]
    subject = subject_tpl.format(label=label)
    detail = (detail or "")[:300]
    base = get_settings().PUBLIC_URL.rstrip("/")
    server_url = f"{base}/servers/{server_id}" if server_id else base
    text = f"{subject}.\n\n{detail + chr(10) + chr(10) if detail else ''}Server page: {server_url}"
    # the HTML body gets escaped copies (detail is a raw hypervisor/job error string)
    label, hostname, detail = html.escape(label), html.escape(hostname or ""), html.escape(detail)
    lead = lead_tpl.format(label=label, hostname=hostname or "no hostname yet")
    return send_email(to, subject, _alert_html(label, hostname, lead, detail, server_url), text=text)


# usage notices (app/usage.py): kind -> (subject template, lead template). Copy is plain and
# factual: what happened, what the allowance is, what happens next.
_USAGE_ALERTS = {
    "transfer-80": (
        "Your server '{label}' has used 80% of its monthly transfer",
        "<b>{label}</b> ({hostname}) has moved {used_gb} GB of its {allowance_gb} GB transfer allowance for "
        "{month} (inbound and outbound combined). {next_80}",
    ),
    "transfer-100": (
        "Your server '{label}' has reached its monthly transfer allowance",
        "<b>{label}</b> ({hostname}) has moved {used_gb} GB in {month}, which is its full {allowance_gb} GB "
        "transfer allowance (inbound and outbound combined). {next_100}",
    ),
    "cpu": (
        "Sustained high CPU on '{label}'",
        "<b>{label}</b> ({hostname}) has averaged {avg_pct}% of its allocated CPU for the last {hours} hours. "
        "If this is expected, ignore this notice. Continuous all-core load affects the other servers on the "
        "host, and mining is not permitted &mdash; see the platform expectations: "
        '<a href="{handbook_url}" style="color:#6a7dff">{handbook_url}</a>.',
    ),
}
ADMIN_FOOTER = "You get this because you're a Warpyard admin. This is a copy of the notice sent to {owner}."


def usage_next_steps(kind: str, action: str, throttle_mbps: int) -> str:
    """The "what happens next" sentence, by threshold and configured cap action."""
    if kind == "transfer-80":
        if action == "throttle":
            return (
                f"At 100% the server's network rate is reduced to {throttle_mbps} Mbps until the 1st of next "
                "month. Usage resets then."
            )
        return "At 100% you will get one more notice. Usage resets on the 1st of next month."
    if action == "throttle":
        return (
            f"Its network rate is now reduced to {throttle_mbps} Mbps; the plan rate is restored on the 1st of "
            "next month. If this level of traffic is expected every month, a larger plan has a larger allowance."
        )
    return (
        "The server keeps running at its normal network rate. Usage resets on the 1st of next month. If this "
        "level of traffic is expected every month, a larger plan has a larger allowance."
    )


def send_usage_alert(
    to: str,
    label: str,
    hostname: str,
    kind: str,
    *,
    server_id: int,
    admin_copy: bool = False,
    owner: str = "",
    month: str = "",
    used_gb: float = 0.0,
    allowance_gb: int = 0,
    action: str = "alert",
    throttle_mbps: int = 0,
    hours: int = 0,
    avg_pct: int = 0,
    samples: int = 0,
) -> bool:
    """Owner (or admin copy) notice about transfer thresholds / sustained CPU. Same best-effort
    semantics and platform-domain skip as send_server_alert."""
    s = get_settings()
    if to.lower().endswith("@" + s.BASE_DOMAIN.lower()):
        return False
    if kind not in _USAGE_ALERTS:
        log.warning("unknown usage alert kind %r", kind)
        return False
    subject_tpl, lead_tpl = _USAGE_ALERTS[kind]
    subject = subject_tpl.format(label=label)
    base = s.PUBLIC_URL.rstrip("/")
    server_url = f"{base}/servers/{server_id}"
    handbook_url = f"{base}/docs/platform#expectations"
    facts = {
        "month": month,
        "used_gb": used_gb,
        "allowance_gb": allowance_gb,
        "hours": hours,
        "avg_pct": avg_pct,
        "handbook_url": handbook_url,
        "next_80": usage_next_steps("transfer-80", action, throttle_mbps),
        "next_100": usage_next_steps("transfer-100", action, throttle_mbps),
    }
    lead_html = lead_tpl.format(label=html.escape(label), hostname=html.escape(hostname or "no hostname yet"), **facts)
    lead_text = html.unescape(lead_tpl.format(label=label, hostname=hostname or "no hostname yet", **facts))
    for tag in ("<b>", "</b>", f'<a href="{handbook_url}" style="color:#6a7dff">', "</a>"):
        lead_text = lead_text.replace(tag, "")
    footer = ADMIN_FOOTER.format(owner=html.escape(owner)) if admin_copy else OWNER_FOOTER
    text = f"{lead_text}\n\nServer page: {server_url}"
    if admin_copy:
        subject = f"[Warpyard] {subject}"
        text += f"\n\n(Admin copy of the notice sent to {owner}.)"
    body = _alert_html(html.escape(label), html.escape(hostname or ""), lead_html, "", server_url, footer=footer)
    return send_email(to, subject, body, text=text)
