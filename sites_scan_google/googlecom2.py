from DrissionPage import ChromiumPage, ChromiumOptions
from time import sleep
import json
import random
import os, datetime, pyautogui, requests
from lib.common import generate_email, generate_phone_number
import re
from cloudsolver.extension import proxies
from twocaptcha import TwoCaptcha

now = datetime.datetime.now()
current_date = now.strftime("%Y-%m-%d")
base_dir = os.getcwd()

screentShotDir = os.path.join(base_dir, "ScreenShotScanGoogle", current_date)
os.makedirs(screentShotDir, exist_ok=True)

def googlecom2(dataRow, website_name, in_user_email, run_mode) : 
    fName = dataRow["Name"].split()[0] # split string based on space to get first name
    lName = dataRow["Name"].split()[-1]# split string based on space to get last name
    screenshot_save_path = screentShotDir + "\\GoogleCom2_" + fName + "-" + lName + ".png"
    # 2026-12-07: this was ChromiumPage(), which attaches to Chrome's
    # default port. DrissionPage caches one page object per browser id, so
    # concurrent scans - the loop runs six - received the SAME browser and
    # screenshotted each other's pages: one customer's search results saved
    # as another customer's scan. auto_port() gives each worker its own.
    _opts = ChromiumOptions().auto_port()
    page = ChromiumPage(addr_or_opts=_opts)
    url = f"https://www.google.com.hk/search?q={fName}+{lName}+{dataRow["Age"]}+{dataRow["City"]}+{dataRow["Zipcode"]}"
    page.get(url)
    sleep(5)
    
    page.get_screenshot(screenshot_save_path)
    # 2026-12-07: this scan used to return a screenshot and nothing else, so
    # 3,824 of 3,855 scan rows had a completely empty data column and the
    # dashboard could only show a picture. The result list is the part a
    # customer can act on, and the part Google's removal form needs.
    try:
        from lib.google_results import read_google_results, summarise
        _found = summarise(read_google_results(page), fName, lName)
    except Exception:
        _found = None
    page.quit()

    return (screenshot_save_path, _found) if _found else screenshot_save_path