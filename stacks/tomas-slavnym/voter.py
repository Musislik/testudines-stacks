import os
from playwright.sync_api import sync_playwright
from playwright_stealth import stealth_sync
import time

def automate_form():
    # Načtení údajů z proměnných prostředí
    username = os.getenv("LOGIN_EMAIL")
    password = os.getenv("LOGIN_PASSWORD")
    target_option = os.getenv("TARGET_OPTION", "Tomáš Basl")

    with sync_playwright() as p:
        # Spuštění prohlížeče na pozadí (headless)
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36")
        
        raw_cookies = os.getenv("RAW_COOKIES", "")
        if raw_cookies:
            print("Načítám cookies z .env souboru (přeskakuji přihlašování)...")
            cookies = []
            for pair in raw_cookies.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    cookies.append({
                        "name": k.strip(),
                        "value": v.strip(),
                        "domain": ".denik.cz",
                        "path": "/"
                    })
            context.add_cookies(cookies)

        page = context.new_page()

        print("Naviguji na stránku...")
        page.goto("https://kutnohorsky.denik.cz/fotbal/anketa-hleda-se-nejoblibenejsi-kapitan-kutnohorska-rozhodne-vase-podpora/?login=1")
        
        # Odsouhlasení cookies lišty
        try:
            page.wait_for_selector("#didomi-notice-agree-button", timeout=5000)
            page.locator("#didomi-notice-agree-button").click()
            print("Cookies odsouhlaseny.")
        except Exception:
            pass
            
        page.wait_for_timeout(3000)

        if not raw_cookies:
            # Původní logika s přihlašováním (která padá na Captcha)
            print("Hledám tlačítko pro hlasování...")
            try:
                page.locator("button", has_text="Tomáš Basl").click(timeout=10000, force=True)
            except Exception as e:
                print(f"Chyba při kliknutí na hlasování: {e}")
                browser.close()
                return
                
            page.wait_for_timeout(3000)
            
            try:
                print("Klikám na Přihlásit se (v modálním okně)...")
                page.get_by_role("button", name="Přihlásit se").click(timeout=10000, force=True)
            except Exception as e:
                print(f"Chyba při kliknutí na přihlásit: {e}")

            page.wait_for_timeout(3000)

            print("Vyplňuji přihlašovací údaje...")
            try:
                page.locator("input[name='login[email]']").wait_for(timeout=10000)
                page.locator("input[name='login[email]']").fill(username)
                page.locator("input[name='login[password]']").fill(password)
                page.locator("button[type='submit']").click(force=True)
            except Exception as e:
                print(f"Chyba při přihlašování (možná se neotevřelo okno): {e}")
                
            page.wait_for_timeout(5000)
        page.screenshot(path="debug_after_login.png")

        print(f"Vybírám možnost po přihlášení a hlasuji...")
        try:
            page.locator("button", has_text="Tomáš Basl").click(timeout=10000, force=True)
            page.wait_for_timeout(2000)
            print("Akce byla úspěšně dokončena.")
        except Exception as e:
            print(f"Chyba při finálním hlasování (nebo už bylo odhlasováno): {e}")
            
        browser.close()


if __name__ == "__main__":
    while True:
        print("Spouštím nový cyklus...")
        automate_form()
        
        print("Čekám 300 sekund...")
        time.sleep(300)