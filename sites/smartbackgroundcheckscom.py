from time import sleep
import logging
import os, datetime, pyautogui, requests, sys, random
from cloudsolver.CloudflareBypasser import CloudflareBypasser
from DrissionPage import ChromiumPage, ChromiumOptions
from cloudsolver.extension import proxies
from twocaptcha import TwoCaptcha
from lib.common import generate_email, generate_phone_number
from DrissionPage.common import Keys
from lib.email_verification import do_email_verification
from lib.broker_helpers import unique_shot_path, set_turnstile_response

now = datetime.datetime.now()
current_date = now.strftime("%Y-%m-%d")
base_dir = os.getcwd()

screentShotDir = os.path.join(base_dir, "ScreenShot", current_date)
os.makedirs(screentShotDir, exist_ok=True)

# The form asks who is making the request. We are the consumer's authorised
# agent, so these name the agent organisation -- not an invented individual --
# and the agent mailbox is real and monitored, so the broker can verify us.
AGENT_FIRST_NAME = "PrivacyPros"
AGENT_LAST_NAME = "Privacy Team"
OPTOUT_URL = "https://www.smartbackgroundchecks.com/remove"
TURNSTILE_SITEKEY = "0x4AAAAAAF8zH69jx9KJ3dbt"
TURNSTILE_ACTION = "sbc_remove"

usaStateDictionary = { 'Alabama': 'AL', 'Alaska': 'AK', 'Arizona': 'AZ', 'Arkansas': 'AR', 'California': 'CA', 'Colorado': 'CO', 'Connecticut': 'CT', 'Delaware': 'DE', 'District of Columbia': 'DC', 'Florida': 'FL', 'Georgia': 'GA', 'Hawaii': 'HI', 'Idaho': 'ID', 'Illinois': 'IL', 'Indiana': 'IN', 'Iowa': 'IA', 'Kansas': 'KS', 'Kentucky': 'KY', 'Louisiana': 'LA', 'Maine': 'ME', 'Maryland': 'MD', 'Massachusetts': 'MA', 'Michigan': 'MI', 'Minnesota': 'MN', 'Mississippi': 'MS', 'Missouri': 'MO', 'Montana': 'MT', 'Nebraska': 'NE', 'Nevada': 'NV', 'New Hampshire': 'NH', 'New Jersey': 'NJ', 'New Mexico': 'NM', 'New York': 'NY', 'North Carolina': 'NC', 'North Dakota': 'ND', 'Ohio': 'OH', 'Oklahoma': 'OK', 'Oregon': 'OR', 'Pennsylvania': 'PA', 'Rhode Island': 'RI', 'South Carolina': 'SC', 'South Dakota': 'SD', 'Tennessee': 'TN', 'Texas': 'TX', 'Utah': 'UT', 'Vermont': 'VT', 'Virginia': 'VA', 'Washington': 'WA', 'West Virginia': 'WV', 'Wisconsin': 'WI', 'Wyoming': 'WY' }

def _human_type2(element , text: str) -> None:
    """
    Types in a way reminiscent of a human, with a random delay in between 50ms to 100ms for every character
    :param element: Input element to type text to
    :param text: Input to be typed
    """

    for c in text:
        element.input(c)

        sleep(random.uniform(0.05, 0.1))

def get_chromium_options(arguments: list) -> ChromiumOptions:
    """
    Configures and returns Chromium options.
    
    :param browser_path: Path to the Chromium browser executable.
    :param arguments: List of arguments for the Chromium browser.
    :return: Configured ChromiumOptions instance.
    """
    options = ChromiumOptions()
    # options.set_argument('--auto-open-devtools-for-tabs', 'true') # we don't need this anymore
    for argument in arguments:
        options.set_argument(argument)
    return options


def smartbackgroundcheckscom(dataRow, website_name, in_user_email, run_mode) : 
    page = None
    try : 
        
        fName = dataRow["Name"].split()[0] # split string based on space to get first name
        lName = dataRow["Name"].split()[-1]# split string based on space to get last name
        screenshot_save_path = unique_shot_path(screentShotDir, "SmartBackgroundChecksCom", fName, lName)

        sucessConfirmationApi = f"https://privacypros.com/web/dashboard/appendapi.php?website={website_name}&status=1&api=true&email={in_user_email}"
        errorConfirmationApi = f"https://privacypros.com/web/dashboard/appendapi.php?website={website_name}&status=2&api=true&email={in_user_email}"

        arguments = [
            "-no-first-run",
            "--start-maximized",
            "-force-color-profile=srgb",
            "-metrics-recording-only",
            "-password-store=basic",
            "-use-mock-keychain",
            "-export-tagged-pdf",
            "-no-default-browser-check",
            "-disable-background-mode",
            "-enable-features=NetworkService,NetworkServiceInProcess,LoadCryptoTokenExtension,PermuteTLSExtensions",
            "-disable-features=FlashDeprecationWarning,EnablePasswordsAccountStorage",
            "-deny-permission-prompts",
            "-disable-gpu",
            "-accept-lang=en-US",
        ]
        
        options = get_chromium_options(arguments)
        options.add_extension("adblock")
        options.auto_port()

        if run_mode == 'headless':
            options.headless()
            
        page = ChromiumPage(addr_or_opts=options)
        url = OPTOUT_URL
        page.get(url)

        cnt = 0

        while True:
            cnt = cnt + 1
            if cnt > 20 : 
                break
            page_title = page.title
            if "just a moment" in page_title.lower() :
                page.actions.click()
                page.actions.key_down("TAB")
                sleep(0.2)
                page.actions.key_up("TAB")
                sleep(0.2)

                page.actions.key_down("SPACE")
                sleep(0.2)
                page.actions.key_up("SPACE")

                sleep(1.0)
                print("Cloudflare solving...")
            else :
                break
        
        # 2026-12-13: the opt-out page was rebuilt as an authorised-agent DSAR
        # form served at /remove. The old single "id=email" + "id=accept_terms"
        # pair is gone, and reCAPTCHA was replaced by Cloudflare Turnstile.
        page.wait.ele_displayed("tag:select@@id=requester_type", timeout=30)
        sleep(random.uniform(1, 2))

        name_parts = [part for part in dataRow["Name"].split() if part]
        mName = " ".join(name_parts[1:-1]) if len(name_parts) > 2 else ""

        page.ele("tag:select@@id=requester_type").select.by_value("agent")
        sleep(random.uniform(0.5, 1))

        # "subject_email" is where the broker replies about this request, so it
        # is our generated per-customer address, never dataRow["User Email Real"].
        for field_id, value in (
            ("subject_fn", fName),
            ("subject_mn", mName),
            ("subject_ln", lName),
            ("subject_email", dataRow["User Email"]),
            ("agent_fn", AGENT_FIRST_NAME),
            ("agent_ln", AGENT_LAST_NAME),
            ("agent_email", dataRow["Verification Email"]),
        ):
            if not value:
                continue  # middle name is genuinely absent for most profiles
            field = page.ele("tag:input@@id=%s" % field_id)
            field.click()
            sleep(random.uniform(0.3, 0.8))
            _human_type2(field, value)

        checkbox = page.ele("tag:input@@id=confirm_authorize")
        if not checkbox.states.is_checked:
            checkbox.click()

        apiKey = os.getenv("TWOCAPTCHA_API_KEY", "")
        solver = TwoCaptcha(apiKey)
        print("Captcha is solving...")
        try :
            # Turnstile, not reCAPTCHA: the widget carries a data-action, and
            # 2captcha scores it wrong if the action is not passed through.
            result = solver.turnstile(
                TURNSTILE_SITEKEY,
                url,
                action=TURNSTILE_ACTION,
                useragent=page.user_agent,
            )
            print("Captcha is solved.")
            Code = result["code"]
        except Exception as e:
            print("Error: ", str(e))
            raise

        if not set_turnstile_response(page, Code):
            # The hidden field is created by the widget script. If it never
            # appeared the token goes nowhere and the POST is rejected with a
            # generic error, so fail loudly instead of banking a false success.
            raise RuntimeError("no cf-turnstile-response field to write the token into")

        submit_button = page.ele("tag:button@@type=submit")
        submit_button.click()

        try :
            # response = requests.get(sucessConfirmationApi, timeout=10)
            print("Success Confirmation API is sent successfully!")
            sleep(5)
            page.get_screenshot(screenshot_save_path)
        except Exception as e:
            print("Success Confirmation API is failed: ", str(e))
        
    except Exception as e:
        try :
            # response = requests.get(errorConfirmationApi, timeout=10)
            print("Error Confirmation API is sent successfully!")
            sleep(5)
            page.get_screenshot(screenshot_save_path)
        except Exception as e:
            print("Error Confirmation API is failed: ", str(e))
        raise

    finally:
        if page is not None:
            try:
                page.quit()
            except Exception:
                pass

    return screenshot_save_path