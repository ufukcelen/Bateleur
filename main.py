import os
import sys
import json
import time
import html
import requests
from typing import Dict, Any

from config import Config
from database import get_storage
from youtube_client import YouTubeClient
from instagram_client import InstagramClient
from tiktok_client import TikTokClient
from moderator import CommentModerator
from notifier import Notifier

HEARTBEAT_FILE = "last_heartbeat.json"

def should_send_heartbeat() -> bool:
    """Otomatik devriyede belirlenen süre (varsayılan 24 saat) dolduysa True döner."""
    if not getattr(Config, "DAILY_HEARTBEAT_ENABLED", True):
        return False
    now = time.time()
    try:
        if os.path.exists(HEARTBEAT_FILE):
            with open(HEARTBEAT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                last_time = data.get("timestamp", 0)
                hours = getattr(Config, "DAILY_HEARTBEAT_HOURS", 24)
                return (now - last_time) >= (hours * 3600)
        return True
    except Exception:
        return True

def record_heartbeat():
    """Son durum bildirim zamanını kaydeder."""
    try:
        with open(HEARTBEAT_FILE, "w", encoding="utf-8") as f:
            json.dump({"timestamp": time.time(), "datetime": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    except Exception as e:
        print(f"[Heartbeat Kayıt Hatası]: {e}")

def run_moderation_cycle(is_manual: bool = False, target_chat_id: Any = None) -> Dict[str, Any]:
    """
    Tek bir tarama döngüsünü çalıştırır:
    - YouTube ve Instagram'daki son içeriklerin yeni yorumlarını tarar.
    - Sadece hakaret varsa delil oluşturup Telegram'a bildirir.
    - is_manual=True ise (/check komutu ile çağrıldıysa) temiz olsa dahi gruba özet bilgi döner.
    """
    print("=" * 60)
    print("🦅 Bateleur - Sosyal Medya Moderasyon & Delil Takip Döngüsü" + (" (MANUEL: /check)" if is_manual else ""))
    if Config.YOUTUBE_CHANNELS:
        print(f"📺 Hedef YouTube Kanalları: {', '.join(Config.YOUTUBE_CHANNELS)} (Son {Config.RECENT_VIDEOS_COUNT} içerik)")
    if Config.INSTAGRAM_PROFILES:
        print(f"📸 Hedef Instagram Profilleri: {', '.join(Config.INSTAGRAM_PROFILES)} (Son {Config.RECENT_INSTAGRAM_POSTS_COUNT} içerik)")
    if Config.TIKTOK_PROFILES:
        print(f"🎵 Hedef TikTok Profilleri: {', '.join(Config.TIKTOK_PROFILES)} (Son {Config.RECENT_TIKTOK_POSTS_COUNT} içerik)")
    print("=" * 60)

    # 1. Servisleri başlat
    storage = get_storage()
    moderator = CommentModerator()
    notifier = Notifier()

    # 2. Kayıtlı işlenmiş ID'leri al
    processed_ids = storage.get_processed_ids()
    print(f"[Durum] Sistemde kayıtlı işlenmiş yorum sayısı: {len(processed_ids)}")

    # 3. Yorumları çek
    all_recent_comments = []
    scanned_yt = []
    scanned_ig = []
    scanned_tt = []

    # 3a. YouTube yorumları
    if Config.YOUTUBE_API_KEY and Config.YOUTUBE_CHANNELS:
        try:
            youtube = YouTubeClient()
            yt_count = 0
            for channel_id in Config.YOUTUBE_CHANNELS:
                try:
                    ch_comments = youtube.get_comments_for_channel(channel_id, video_count=Config.RECENT_VIDEOS_COUNT)
                    all_recent_comments.extend(ch_comments)
                    yt_count += len(ch_comments)
                except Exception as e:
                    print(f"[HATA] YouTube ({channel_id}) yorumları çekilemedi: {e}")
            scanned_yt = getattr(youtube, "scanned_videos", [])
            print(f"[YouTube] Toplam {yt_count} adet yorum toplandı.")
        except Exception as e:
            print(f"[YouTube Başlatma Hatası]: {e}")
    else:
        print("[YouTube] YOUTUBE_API_KEY veya kanal listesi tanımlı değil, atlanıyor.")

    # 3b. Instagram yorumları (Meta API ve login gerektirmez - Apify Scraper)
    if Config.APIFY_API_TOKEN and Config.INSTAGRAM_PROFILES:
        try:
            instagram = InstagramClient()
            ig_count = 0
            for profile in Config.INSTAGRAM_PROFILES:
                try:
                    ig_comments = instagram.get_comments_for_profile(
                        profile,
                        post_count=Config.RECENT_INSTAGRAM_POSTS_COUNT,
                        max_comments_per_post=Config.MAX_COMMENTS_PER_INSTAGRAM_POST
                    )
                    all_recent_comments.extend(ig_comments)
                    ig_count += len(ig_comments)
                except Exception as e:
                    print(f"[HATA] Instagram (@{profile}) yorumları çekilemedi: {e}")
            scanned_ig = getattr(instagram, "scanned_posts", [])
            print(f"[Instagram] Toplam {ig_count} adet yorum toplandı.")
        except Exception as e:
            print(f"[Instagram Başlatma Hatası]: {e}")
    else:
        if not Config.APIFY_API_TOKEN and Config.INSTAGRAM_PROFILES:
            print("[Instagram] UYARI: INSTAGRAM_PROFILES tanımlı ancak APIFY_API_TOKEN girilmemiş. Instagram atlandı.")

    # 3c. TikTok yorumları (Resmi API ve giriş gerektirmez - Apify Scraper)
    if Config.APIFY_API_TOKEN and Config.TIKTOK_PROFILES:
        try:
            tiktok = TikTokClient()
            tt_comments = tiktok.get_comments_for_profiles(
                Config.TIKTOK_PROFILES,
                video_count=Config.RECENT_TIKTOK_POSTS_COUNT,
                max_comments_per_video=Config.MAX_COMMENTS_PER_TIKTOK_POST
            )
            all_recent_comments.extend(tt_comments)
            scanned_tt = getattr(tiktok, "scanned_videos", [])
            print(f"[TikTok] Toplam {len(tt_comments)} adet yorum toplandı.")
        except Exception as e:
            print(f"[TikTok Başlatma Hatası]: {e}")
    else:
        if not Config.APIFY_API_TOKEN and Config.TIKTOK_PROFILES:
            print("[TikTok] UYARI: TIKTOK_PROFILES tanımlı ancak APIFY_API_TOKEN girilmemiş. TikTok atlandı.")

    print(f"\n[Havuz] Toplam {len(all_recent_comments)} adet yorum toplandı.")

    # Hedef özet metni (Manuel tarama Telegram raporu için)
    sources_summary = []
    if Config.YOUTUBE_CHANNELS and Config.YOUTUBE_API_KEY:
        sources_summary.append(f"📺 <b>YouTube:</b> <i>{', '.join(Config.YOUTUBE_CHANNELS)}</i>")
    if Config.INSTAGRAM_PROFILES and Config.APIFY_API_TOKEN:
        sources_summary.append(f"📸 <b>Instagram:</b> <i>{', '.join(Config.INSTAGRAM_PROFILES)}</i>")
    if Config.TIKTOK_PROFILES and Config.APIFY_API_TOKEN:
        sources_summary.append(f"🎵 <b>TikTok:</b> <i>{', '.join(Config.TIKTOK_PROFILES)}</i>")
    sources_text = "\n".join(sources_summary) if sources_summary else "<i>Sosyal medya hesapları</i>"

    # 4. Sadece yeni olanları filtrele
    new_comments = [c for c in all_recent_comments if c["comment_id"] not in processed_ids]
    
    # Sayım özetleri
    yt_comments_count = len([c for c in all_recent_comments if c.get("platform") == "YouTube"])
    ig_comments_count = len([c for c in all_recent_comments if c.get("platform") == "Instagram"])
    tt_comments_count = len([c for c in all_recent_comments if c.get("platform") == "TikTok"])

    # Tarih formatlayıcı (Örn: 2026-10-31T... -> 31 Eki)
    def _format_date(iso_str: str) -> str:
        if not iso_str:
            return ""
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            months = ["", "Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]
            return f"{dt.day} {months[dt.month]}"
        except Exception:
            return ""

    # Aynı URL ve başlıkların mükerrer listelenmesini önle
    seen_keys = set()
    unique_yt = []
    for v in scanned_yt:
        u = v.get("url", "").strip()
        t = v.get("title", "").strip().lower()
        key = (u, t)
        if u and key not in seen_keys:
            seen_keys.add(key)
            seen_keys.add(u)
            unique_yt.append(v)

    unique_ig = []
    for p in scanned_ig:
        u = p.get("url", "").strip()
        t = p.get("title", "").strip().lower()
        key = (u, t)
        if u and key not in seen_keys:
            seen_keys.add(key)
            seen_keys.add(u)
            unique_ig.append(p)

    unique_tt = []
    for v in scanned_tt:
        u = v.get("url", "").strip()
        t = v.get("title", "").strip().lower()
        key = (u, t)
        if u and key not in seen_keys:
            seen_keys.add(key)
            seen_keys.add(u)
            unique_tt.append(v)

    # Kontrol edilen içeriklerin tıklanabilir link listesi
    links_lines = []
    if unique_yt:
        links_lines.append("📺 <b>YouTube Videoları:</b>")
        for v in unique_yt:
            v_title = html.escape(v.get("title", "Video")[:45])
            d_str = _format_date(v.get("published_at", ""))
            date_badge = f" [<code>{d_str}</code>]" if d_str else ""
            links_lines.append(f"• <a href=\"{v['url']}\">{v_title}</a>{date_badge} ({html.escape(v.get('channel', ''))})")

    if unique_ig:
        if links_lines:
            links_lines.append("")
        links_lines.append("📸 <b>Instagram Gönderileri:</b>")
        for p in unique_ig:
            p_title = html.escape(p.get("title", "Gönderi")[:45])
            d_str = _format_date(p.get("published_at", ""))
            date_badge = f" [<code>{d_str}</code>]" if d_str else ""
            links_lines.append(f"• <a href=\"{p['url']}\">{p_title}</a>{date_badge} ({html.escape(p.get('channel', ''))})")

    if unique_tt:
        if links_lines:
            links_lines.append("")
        links_lines.append("🎵 <b>TikTok Videoları:</b>")
        for t in unique_tt:
            t_title = html.escape(t.get("title", "TikTok Videosu")[:45])
            d_str = _format_date(t.get("published_at", ""))
            date_badge = f" [<code>{d_str}</code>]" if d_str else ""
            links_lines.append(f"• <a href=\"{t['url']}\">{t_title}</a>{date_badge} ({html.escape(t.get('channel', ''))})")

    links_block = "\n".join(links_lines)
    links_section = f"\n\n🔗 <b>Kontrol Edilen İçerik Linkleri:</b>\n{links_block}" if links_block else ""

    dest_chat = target_chat_id or Config.TELEGRAM_CHAT_ID
    is_heartbeat_due = (not is_manual) and should_send_heartbeat()
    should_send_summary = (is_manual or is_heartbeat_due) and bool(Config.TELEGRAM_BOT_TOKEN and dest_chat)

    counts_summary = [f"• YouTube: {yt_comments_count} yorum kontrol edildi", f"• Instagram: {ig_comments_count} yorum kontrol edildi"]
    if Config.TIKTOK_PROFILES:
        counts_summary.append(f"• TikTok: {tt_comments_count} yorum kontrol edildi")
    counts_text = "\n".join(counts_summary)

    if not new_comments:
        print("✅ İncelenecek YENİ yorum bulunamadı.")
        if should_send_summary:
            title_tag = "✅ <b>Bateleur Taraması Tamamlandı (Manuel)</b>" if is_manual else "🦅 <b>Bateleur Günlük Devriye Raporu</b>"
            status_desc = "✨ <b>Tüm yorumlar temiz.</b> Yeni bir hakaret veya tehdit tespit edilmedi." if is_manual else "✨ <b>Sistem Devriyede:</b> Yeni bir hakaret veya tehdit tespit edilmedi. Tüm kanallar aktif olarak korunuyor."
            msg = (
                f"{title_tag}\n\n"
                f"{sources_text}\n\n"
                f"📊 <b>İncelenen Yorum Sayıları:</b>\n"
                f"{counts_text}"
                f"{links_section}\n\n"
                f"{status_desc}"
            )
            try:
                tg_res = requests.post(
                    f"https://api.telegram.org/bot{Config.TELEGRAM_BOT_TOKEN}/sendMessage",
                    json={"chat_id": dest_chat, "text": msg, "parse_mode": "HTML"},
                    timeout=15
                )
                if tg_res.status_code == 200:
                    print(f"[Telegram] Rapor başarıyla iletildi ({dest_chat}).")
                    record_heartbeat()
                else:
                    print(f"[Telegram Rapor HATA]: {tg_res.status_code} - {tg_res.text}")
            except Exception as e:
                print(f"[Telegram Gönderim Hatası]: {e}")
        return {"status": "success", "new_comments_count": 0, "offensive_count": 0}

    print(f"🔍 İncelenecek YENİ yorum sayısı: {len(new_comments)}")

    # 5. Gemini ile analiz et
    analyzed_comments = moderator.analyze_comments(new_comments)

    # 6. Hakaret içerenleri bildir
    offensive_count = 0
    for comment in analyzed_comments:
        if comment.get("is_offensive", False):
            offensive_count += 1
            notifier.send_alert(comment)

    # 7. İncelenen yorumları kaydet
    new_ids = [c["comment_id"] for c in new_comments]
    storage.mark_as_processed(new_ids)
    print(f"💾 {len(new_ids)} adet yeni yorum işlendi olarak kaydedildi.")

    if should_send_summary:
        title_tag = "✅ <b>Bateleur Taraması Tamamlandı (Manuel)</b>" if is_manual else "🦅 <b>Bateleur Günlük Devriye Raporu</b>"
        status_line = (
            "✨ <b>Tüm yorumlar temiz!</b> Yeni bir hakaret veya tehdit tespit edilmedi."
            if offensive_count == 0 else
            f"🚨 <b>{offensive_count} adet hakaret/tehdit tespit edildi</b> ve delil kartları iletildi."
        )
        msg = (
            f"{title_tag}\n\n"
            f"{sources_text}\n\n"
            f"🔍 <b>{len(new_comments)}</b> yeni yorum Gemini AI ile analiz edildi.\n"
            f"{counts_text}"
            f"{links_section}\n\n"
            f"{status_line}"
        )
        try:
            tg_res = requests.post(
                f"https://api.telegram.org/bot{Config.TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": dest_chat, "text": msg, "parse_mode": "HTML"},
                timeout=15
            )
            if tg_res.status_code == 200:
                print(f"[Telegram] Rapor başarıyla iletildi ({dest_chat}).")
                record_heartbeat()
            else:
                print(f"[Telegram Rapor HATA]: {tg_res.status_code} - {tg_res.text}")
        except Exception as e:
            print(f"[Telegram Gönderim Hatası]: {e}")

    summary = {
        "status": "success",
        "processed_comments": len(new_comments),
        "offensive_count": offensive_count
    }
    # Render sunucusunu canlı tut
    try:
        requests.get("https://bateleur-gk12.onrender.com/healthz", timeout=5)
    except Exception:
        pass
    print(f"🏁 Döngü tamamlandı. Yeni İncelenen: {len(new_comments)}, Hakaret: {offensive_count}")
    return summary

def handle_cloud_function(request):
    """
    Google Cloud Functions HTTP Giriş Noktası.
    Hem Cloud Scheduler periyodik çağrılarını hem de Telegram'dan gelen /check Webhook isteklerini karşılar.
    """
    try:
        is_manual = False
        request_json = request.get_json(silent=True) or {}
        
        # Telegram Webhook isteği mi kontrol et
        if "message" in request_json:
            msg_text = request_json["message"].get("text", "").strip()
            if msg_text.startswith("/check"):
                is_manual = True

        result = run_moderation_cycle(is_manual=is_manual)
        return (result, 200, {"Content-Type": "application/json"})
    except Exception as e:
        print(f"[HATA]: {e}")
        return ({"status": "error", "message": str(e)}, 500, {"Content-Type": "application/json"})

if __name__ == "__main__":
    import os
    is_check = "--check" in sys.argv or os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
    try:
        run_moderation_cycle(is_manual=is_check)
    except KeyboardInterrupt:
        print("\nİşlem durduruldu.")
    except Exception as exc:
        print(f"\n❌ Bir hata oluştu: {exc}")
        sys.exit(1)
