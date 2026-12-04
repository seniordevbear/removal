from DrissionPage import ChromiumPage, ChromiumOptions
from time import sleep
import json
import random
import os, datetime, pyautogui, requests
from lib.common import generate_email, generate_phone_number
from twocaptcha import TwoCaptcha
from lib.broker_helpers import unique_shot_path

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

def make_standard (num) :
    ret = str(num)
    if len(ret) < 2 : ret = "0" + ret

    return ret 

def fill_input_data(page, dataRow) : 
    
    fName = dataRow["Name"].split()[0] # split string based on space to get first name
    lName = dataRow["Name"].split()[-1]# split string based on space to get last name 

    fName_input = page.ele("tag:input@@id=form_005d_fld_0")
    fName_input.click()
    print("typing the first name...")
    sleep(random.uniform(0.1,0.5))
    _human_type2(fName_input, fName)

    lName_input = page.ele("tag:input@@id=form_005d_fld_1")
    lName_input.click()
    print("typing the last name...")
    sleep(random.uniform(0.1,0.5))
    _human_type2(lName_input, lName)

    email_input = page.ele("tag:input@@id=form_005d_fld_2")
    email_input.click()
    print("typing the email...")
    sleep(random.uniform(0.1,0.5))
    _human_type2(email_input, generate_email(dataRow["Name"]))

    zipcode_input = page.ele("tag:input@@id=form_005d_fld_3")
    zipcode_input.click()
    sleep(random.uniform(0.1,0.5))
    _human_type2(zipcode_input, str(dataRow["Zipcode"]))

    office_select = page.ele("tag:select@@id=form_005d_fld_4")
    office_select.select.by_text("Darwin")

    message_textarea = page.ele("tag:textarea@@id=form_005d_fld_7")
    message_textarea.click()
    sleep(random.uniform(0.1,0.5))
    _human_type2(message_textarea, "I want to remove my info from your site.")

    agree_checkbox = page.ele("tag:label@@for=form_005d_fld_10-0")
    agree_checkbox.click()

    apiKey = os.getenv("TWOCAPTCHA_API_KEY", "")
    solver = TwoCaptcha(apiKey)
    print("Captcha is solving...")
    try :
        site_key = "6LctqAsUAAAAAK3jaxOkexQ-5vz4zpy0oMlFhWOv"
        site_url = page.url
        result = solver.recaptcha(site_key, site_url)
        print("Captcha is solved.")
        print(result["code"])
        Code = result["code"]
    except Exception as e:
        pass
        raise

    iframe_container = page.ele("tag:iframe@@title=reCAPTCHA")
    recaptcha_input_token = iframe_container.ele("tag:input@@id=recaptcha-token")
    recaptcha_input_token.set.attr("value", Code)

    textarea_token = page.ele("tag:textarea@@id=g-recaptcha-response")
    textarea_token.set.innerHTML(Code)

    iframe_container1 = page.ele("tag:iframe@@title=recaptcha challenge expires in two minutes")
    recaptcha_input_token1 = iframe_container1.ele("tag:input@@id=recaptcha-token")
    recaptcha_input_token1.set.attr("value", Code)


    sleep(random.uniform(0.5, 1))

    submit_button = page.ele("tag:input@@id=form_005d_ao_submit_input")
    submit_button.run_js("this.click();")


def bdocom(dataRow, website_name, in_user_email, run_mode) : 
    page = None
    try : 
        fName = dataRow["Name"].split()[0] # split string based on space to get first name
        lName = dataRow["Name"].split()[-1]# split string based on space to get last name 
        screenshot_save_path = unique_shot_path(screentShotDir, "BdoCom", fName, lName)
        
        sucessConfirmationApi = f"https://privacypros.com/web/dashboard/appendapi.php?website={website_name}&status=1&api=true&email={in_user_email}"
        errorConfirmationApi = f"https://privacypros.com/web/dashboard/appendapi.php?website={website_name}&status=2&api=true&email={in_user_email}"

        arguments = [
            "-no-first-run",
            "--start-maximized",
            "-disable-javascript",
            "-disable-gpu",
            "-disable-sensors",
        ]

        options = get_chromium_options(arguments).auto_port()

        #Launch Website
        page = ChromiumPage(addr_or_opts=options)
        # page.load_mode=None
        page.get("https://www.bdo.com.au/en-au/content/forms/opt-out-your-details")

        fill_input_data(page, dataRow)
        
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