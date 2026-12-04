from DrissionPage import ChromiumPage, ChromiumOptions
from time import sleep
import json
import random
import os, datetime, pyautogui, requests, sys
from lib.common import generate_email, generate_phone_number
from twocaptcha import TwoCaptcha
from lib.broker_helpers import unique_shot_path

api_key = os.getenv("TWOCAPTCHA_API_KEY", "")
solver = TwoCaptcha(api_key)

now = datetime.datetime.now()
current_date = now.strftime("%Y-%m-%d")
base_dir = os.getcwd()

screentShotDir = os.path.join(base_dir, "ScreenShot", current_date)
os.makedirs(screentShotDir, exist_ok=True)

def get_chromium_options(arguments: list) -> ChromiumOptions:
    """
    Configures and returns Chromium options.
    
    :param browser_path: Path to the Chromium browser executable.
    :param arguments: List of arguments for the Chromium browser.
    :return: Configured ChromiumOptions instance.
    """
    options = ChromiumOptions()
    # options.no_imgs(True)
    # options.no_imgs(True).mute(True).no_js(True)
    # options.set_argument('--auto-open-devtools-for-tabs', 'true') # we don't need this anymore
    for argument in arguments:
        options.set_argument(argument)
    return options

def _human_type2(element , text: str) -> None:
    """
    Types in a way reminiscent of a human, with a random delay in between 50ms to 100ms for every character
    :param element: Input element to type text to
    :param text: Input to be typed
    """

    for c in text:
        element.input(c)

        sleep(random.uniform(0.05, 0.1))

def make_standard_num(num) :
    ret = str(num)
    if len(ret) < 2 : ret = "0" + ret

    return ret


def leadsmarketcom(dataRow, website_name, in_user_email, run_mode) : 
    page = None
    try : 
        
        fName = dataRow["Name"].split()[0] # split string based on space to get first name
        lName = dataRow["Name"].split()[-1]# split string based on space to get last name
        screenshot_save_path = unique_shot_path(screentShotDir, "LeadsMarketCom", fName, lName)

        sucessConfirmationApi = f"https://privacypros.com/web/dashboard/appendapi.php?website={website_name}&status=1&api=true&email={in_user_email}"
        errorConfirmationApi = f"https://privacypros.com/web/dashboard/appendapi.php?website={website_name}&status=2&api=true&email={in_user_email}"

        arguments = [
            "-no-first-run",
            "--start-maximized",
            # "--incognito",
            "-disable-javascript",
            "-disable-gpu",
            "-disable-sensors",
        ]

        print(generate_phone_number())
        options = get_chromium_options(arguments).auto_port()

        if run_mode == "headless" :
            options.headless()
        
        #Launch Website
        page = ChromiumPage(addr_or_opts=options)
        page.get("https://leadsmarket.com/")

        sleep(random.uniform(1, 2))      
       
        donotSell_btn = page.ele("tag:a@@text()=Do Not Sell My Personal Information")
        donotSell_btn.click()
        
        form_container = page.ele("tag:form@@id=doNotSellForm")
        print(form_container)

        fName_input = form_container.ele("tag:input@@id=ccpa-first-name")
        fName_input.click()
        print("typing the first name...")
        sleep(random.uniform(0.1,0.5))
        _human_type2(fName_input, fName)

        lName_input = form_container.ele("tag:input@@id=ccpa-last-name")
        lName_input.click()
        print("typing the last name...")
        sleep(random.uniform(0.1,0.5))
        _human_type2(lName_input, lName)

        email_input = form_container.ele("tag:input@@id=ccpa-email")
        email_input.click()
        print("typing the email name...")
        sleep(random.uniform(0.1,0.5))
        _human_type2(email_input, generate_email(dataRow["Name"]))

        phone_input = form_container.ele("tag:input@@id=ccpa-phone-number")
        phone_input.click()
        print("typing the phone number...")
        sleep(random.uniform(0.1,0.5))
        _human_type2(phone_input, generate_phone_number())

        checkbox = form_container.ele("tag:label@@class=ccpa-form-checkbox")
        checkbox.click()

        print("Captcha solving...")
        apiKey = os.getenv("TWOCAPTCHA_API_KEY", "")
        solver = TwoCaptcha(apiKey)
        try : 
            site_key = "6LcfIcIqAAAAAOJS5NOteySwkkUiFQyYSdCZ-rak"
            site_url = "https://leadsmarket.com/"

            result = solver.recaptcha(site_key, site_url)
            code = result["code"]
            print(code)
        except Exception as e:
            print("Error:", str(e))
            raise
        sleep(1)

        recaptchaToken_input = form_container.ele("tag:input@@name=recaptchaToken")
        print(recaptchaToken_input)
        recaptchaToken_input.set.attr("value", code)
        sleep(0.1)
        
        submit_button = page.ele("tag:button@@text()=submit")
        submit_button.click()

        sleep(2)

        form_container1 = page.ele("tag:form@@id=confirm")
        confirm_btn = form_container1.ele("tag:button@@text()=Confirm")
        confirm_btn.click()

        sleep(3)
        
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