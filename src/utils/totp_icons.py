"""Offline curated service badge registry for 2FA entries (zero external network calls)."""

from __future__ import annotations

import hashlib

_SERVICES: list[tuple[tuple[str, ...], str, str, str, str]] = [
    (("google", "gmail", "youtube", "gsuite", "workspace"), "G", "#EA4335", "#FFFFFF", "Google"),
    (("facebook", "meta", "messenger"), "f", "#1877F2", "#FFFFFF", "Facebook"),
    (("instagram",), "IG", "#C13584", "#FFFFFF", "Instagram"),
    (("tiktok",), "TT", "#111827", "#FFFFFF", "TikTok"),
    (("twitter", "x.com", "x / twitter"), "X", "#0F172A", "#FFFFFF", "X"),
    (("github",), "GH", "#24292F", "#FFFFFF", "GitHub"),
    (("gitlab",), "GL", "#FC6D26", "#FFFFFF", "GitLab"),
    (("discord",), "DC", "#5865F2", "#FFFFFF", "Discord"),
    (("telegram",), "TG", "#229ED9", "#FFFFFF", "Telegram"),
    (
        ("microsoft", "outlook", "hotmail", "azure", "office"),
        "MS",
        "#0078D4",
        "#FFFFFF",
        "Microsoft",
    ),
    (("apple", "icloud"), "AP", "#1F2937", "#FFFFFF", "Apple"),
    (("amazon", "aws"), "AZ", "#FF9900", "#111827", "Amazon"),
    (("cloudflare",), "CF", "#F38020", "#FFFFFF", "Cloudflare"),
    (("stripe",), "ST", "#635BFF", "#FFFFFF", "Stripe"),
    (("paypal",), "PP", "#003087", "#FFFFFF", "PayPal"),
    (("payoneer",), "PY", "#FF4800", "#FFFFFF", "Payoneer"),
    (("binance",), "BN", "#F0B90B", "#111827", "Binance"),
    (("coinbase",), "CB", "#0052FF", "#FFFFFF", "Coinbase"),
    (("okx",), "OK", "#111827", "#FFFFFF", "OKX"),
    (("bybit",), "BB", "#F7A600", "#111827", "Bybit"),
    (("kraken",), "KR", "#5741D9", "#FFFFFF", "Kraken"),
    (("kucoin",), "KC", "#24AE8F", "#FFFFFF", "KuCoin"),
    (("shopee",), "SP", "#EE4D2D", "#FFFFFF", "Shopee"),
    (("shopify",), "SF", "#95BF47", "#111827", "Shopify"),
    (("linkedin",), "in", "#0A66C2", "#FFFFFF", "LinkedIn"),
    (("slack",), "SL", "#4A154B", "#FFFFFF", "Slack"),
    (("notion",), "N", "#191919", "#FFFFFF", "Notion"),
    (("figma",), "FG", "#F24E1E", "#FFFFFF", "Figma"),
    (("reddit",), "RD", "#FF4500", "#FFFFFF", "Reddit"),
    (("twitch",), "TW", "#9146FF", "#FFFFFF", "Twitch"),
    (("steam",), "SM", "#1B2838", "#FFFFFF", "Steam"),
    (("bitwarden",), "BW", "#175DDC", "#FFFFFF", "Bitwarden"),
    (("1password", "onepassword"), "1P", "#0094F5", "#FFFFFF", "1Password"),
    (("digitalocean",), "DO", "#0080FF", "#FFFFFF", "DigitalOcean"),
    (("vercel",), "V", "#111827", "#FFFFFF", "Vercel"),
    (("openai", "chatgpt"), "OA", "#10A37F", "#FFFFFF", "OpenAI"),
    (("anthropic", "claude"), "AN", "#D97757", "#FFFFFF", "Anthropic"),
    (("proton", "protonmail"), "PM", "#6D4AFF", "#FFFFFF", "Proton"),
    (("zalo",), "ZL", "#0068FF", "#FFFFFF", "Zalo"),
    (("dropbox",), "DB", "#0061FF", "#FFFFFF", "Dropbox"),
    (("namecheap",), "NC", "#DE3723", "#FFFFFF", "Namecheap"),
    (("daytona",), "DT", "#0F172A", "#FFFFFF", "Daytona"),
    (("godaddy",), "GD", "#1BDBDB", "#111827", "GoDaddy"),
    (("supabase",), "SB", "#3ECF8E", "#111827", "Supabase"),
    (("render",), "RN", "#46E3B7", "#111827", "Render"),
    (("huggingface", "hugging face"), "HF", "#FFD21E", "#111827", "HuggingFace"),
    (("gemini",), "GM", "#4285F4", "#FFFFFF", "Gemini"),
    (("deepseek",), "DS", "#4D6BFE", "#FFFFFF", "DeepSeek"),
    (("groq",), "GQ", "#F55036", "#FFFFFF", "Groq"),
    (("resend",), "RS", "#111827", "#FFFFFF", "Resend"),
    (("twilio",), "TL", "#F22F46", "#FFFFFF", "Twilio"),
    (("linear",), "LN", "#5E6AD2", "#FFFFFF", "Linear"),
]

_FALLBACK_PALETTE: tuple[tuple[str, str], ...] = (
    ("#334155", "#FFFFFF"),
    ("#0F766E", "#FFFFFF"),
    ("#4338CA", "#FFFFFF"),
    ("#B45309", "#FFFFFF"),
    ("#BE123C", "#FFFFFF"),
    ("#1D4ED8", "#FFFFFF"),
    ("#4D7C0F", "#FFFFFF"),
    ("#6D28D9", "#FFFFFF"),
)


def resolve_service_badge(issuer: str, account: str = "") -> dict[str, str]:
    """Return an offline visual badge dict: {glyph, bg, fg, label}."""
    issuer_clean = (issuer or "").strip()
    account_clean = (account or "").strip()
    target = (issuer_clean or account_clean).casefold()
    if target:
        for keys, glyph, bg, fg, label in _SERVICES:
            if any(k in target for k in keys):
                return {"glyph": glyph, "bg": bg, "fg": fg, "label": label}

    seed = issuer_clean or account_clean or "?"
    words = [w for w in seed.replace("@", " ").replace(".", " ").split() if w]
    glyph = (words[0][0] + words[1][0]).upper() if len(words) >= 2 else seed[:2].upper()
    digest = hashlib.blake2b(seed.casefold().encode("utf-8"), digest_size=2).digest()
    bg, fg = _FALLBACK_PALETTE[int.from_bytes(digest, "big") % len(_FALLBACK_PALETTE)]
    return {"glyph": glyph, "bg": bg, "fg": fg, "label": seed}
