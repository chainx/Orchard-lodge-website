import os
import sys
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from datetime import datetime, date
from zoneinfo import ZoneInfo
import shutil
import base64
import json
import string
import secrets

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions
from selenium.webdriver.support.ui import Select, WebDriverWait
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service
from webdriver_manager.firefox import GeckoDriverManager

import django
django.setup()

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from main.models import global_variables, sefton_action_item, sefton_login_details

SEFTON_TIMEZONE = ZoneInfo('Europe/London')
SEFTON_PDF_FILENAME = 'Remittance Advice Provider Payments by Period report.pdf'

origin = 'https://providerportal.sefton.gov.uk'
base_url = origin + '/ProviderPortal_IAS_Live/secure/'

options = Options()
options.add_argument('--headless')
options.set_preference("browser.download.folderList", 2)
options.set_preference("browser.download.manager.showWhenStarting", False)
options.set_preference("browser.download.dir", str(settings.MEDIA_REMITTANCE))
# Keep the embedded preview from starting a second, automatic PDF download.
# download_sefton_pdf saves the exported PDF explicitly.
options.set_preference("pdfjs.disabled", False)

def get_latest_action_items():
    driver = webdriver.Firefox(options=options, service=Service(GeckoDriverManager().install()))
    driver = login(driver)
    action_items = check_for_new_sefton_action_items(driver)
    driver.quit()

    downloaded_at = timezone.now()
    for action_id, action_item in action_items:
        action_item['downloaded_at'] = downloaded_at
        sefton_action_item.objects.update_or_create(action_id=action_id, defaults=action_item)
    variables = global_variables.load()
    variables.last_action_item_downloaded_at = downloaded_at
    variables.save()

def get_remittance_advice(period_id=None, download_csv=True, download_pdf=True):	   
    driver = webdriver.Firefox(options=options, service=Service(GeckoDriverManager().install()))
    try:
        driver = login(driver)
        period_range = download_sefton_statements(driver, period_id, download_csv, download_pdf)
    finally:
        driver.quit()

    filename = file_manipulation(period_range)
    variables = global_variables.load()
    variables.last_remittance_advice_downloaded_at = timezone.now()
    variables.save()
    return filename

def get_historical_remittance_advice(min_date, max_date):
    driver = webdriver.Firefox(options=options, service=Service(GeckoDriverManager().install()))
    driver = login(driver)
    
    period_ids = download_sefton_statements(driver, min_date=min_date, max_date=max_date)
    for period_id in period_ids:
        period_range = download_sefton_statements(driver, period_id)
        file_manipulation(period_range)
    driver.quit()

def file_manipulation(period_range):
    year = period_range.split(' - ')[1].split('/')[-1]
    period_range = ' - '.join([datetime.strptime(date,"%d/%m/%Y").strftime("%d %B") for date in period_range.split(' - ')])
    dir = os.path.join(settings.MEDIA_REMITTANCE, year)
    os.makedirs(dir, exist_ok=True)
    file_number = len(os.listdir(dir)) // 2 + 1
    filename = f'{file_number}. {period_range}'
    shutil.move(os.path.join(settings.MEDIA_REMITTANCE, 'report_export.csv'), os.path.join(settings.MEDIA_REMITTANCE, year, filename+'.csv'))
    shutil.move(
        os.path.join(settings.MEDIA_REMITTANCE, SEFTON_PDF_FILENAME),
        os.path.join(settings.MEDIA_REMITTANCE, year, filename+'.PDF')
    )
    return os.path.join(settings.MEDIA_REMITTANCE, year, filename+'.csv')


# ======================================================================================================================


def login(driver):                  
    SEFTON_LOGIN_DETAILS = sefton_login_details.objects.get(id=1)
    email, password, passcode = SEFTON_LOGIN_DETAILS.email, SEFTON_LOGIN_DETAILS.password, SEFTON_LOGIN_DETAILS.passcode

    driver.get(base_url+'home.aspx')

    email_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_txtEmail')
    password_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_txtPassword')
    email_field.send_keys(email)
    password_field.send_keys(password)

    login_button = driver.find_element(By.ID, 'ContentPlaceHolderMain_btnLogin')
    login_button.click()

    if driver.current_url != base_url + 'loginsecuritycode.aspx?redirect=providerselect.aspx':
        update_password_from_webpage(driver, password)

    first_digit_value = driver.find_element(By.ID, 'ContentPlaceHolderMain_lblSecurityCodePromptDigit1').text[0]
    first_digit_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_validatingDropDownListDigit1')
    Select(first_digit_field).select_by_visible_text(passcode[int(first_digit_value)-1])
    second_digit_value = driver.find_element(By.ID, 'ContentPlaceHolderMain_lblSecurityCodePromptDigit2').text[0]
    second_digit_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_validatingDropDownListDigit2')
    Select(second_digit_field).select_by_visible_text(passcode[int(second_digit_value)-1])

    submit_button = driver.find_element(By.ID, 'ContentPlaceHolderMain_btnOK')
    submit_button.click()

    return driver

def download_sefton_statements(driver, period_id=None, download_csv=True, download_pdf=True, min_date=None, max_date=None):
    driver.get(base_url+'report.aspx?report=404001')

    contract_selection = Select(driver.find_element(By.ID, 'ContentPlaceHolderMain_repeaterParams_ContractID_0'))
    contract_selection.select_by_visible_text('Orchard Lodge Care Home')

    period_selection_element = driver.find_element(By.ID, "ContentPlaceHolderMain_repeaterParams_ContractPaymentPeriodID_2")
    period_selection = Select(period_selection_element)
    if period_id:
        period_selection.select_by_value(period_id)
    if min_date or max_date:
        return [option.get_attribute('value') for option in period_selection.options if filter_options(option, min_date, max_date)][::-1]
    period_range = period_selection.first_selected_option.text

    if download_csv:
        download_csv_button = driver.find_element(By.ID, 'ContentPlaceHolderMain_btnDownload')
        download_csv_button.click()

    if download_pdf:
        generate_pdf_button = driver.find_element(By.ID, 'ContentPlaceHolderMain_btnView')
        generate_pdf_button.click()

        download_sefton_pdf(driver)
    
    return period_range


def download_sefton_pdf(driver):
    # The exported URL can return 404 on a second request, even while Firefox
    # displays the PDF. Read the document already loaded by its PDF.js viewer.
    wait = WebDriverWait(driver, 30)
    try:
        wait.until(expected_conditions.frame_to_be_available_and_switch_to_it((
            By.CSS_SELECTOR,
            '#ContentPlaceHolderMain_panelWebReportViewer iframe[title="Report viewer"]',
        )), 'Sefton did not create a report viewer within 30 seconds.')
        wait.until(lambda browser: browser.execute_script("""
            const app = window.PDFViewerApplication ||
                window.wrappedJSObject?.PDFViewerApplication;
            return Boolean(app?.pdfDocument);
        """), 'The Sefton PDF did not load in the Firefox viewer within 30 seconds.')

        driver.set_script_timeout(60)
        result = driver.execute_async_script("""
            const done = arguments[arguments.length - 1];
            (async function () {
                try {
                    const app = window.PDFViewerApplication ||
                        window.wrappedJSObject?.PDFViewerApplication;
                    const document = app.pdfDocument;
                    await document.getDownloadInfo();
                    const bytes = await document.getData();
                    const data = await new Promise((resolve, reject) => {
                        const reader = new FileReader();
                        reader.onload = () => resolve(reader.result.split(',')[1]);
                        reader.onerror = () => reject(new Error('Could not read loaded PDF'));
                        reader.readAsDataURL(new Blob([bytes], {type: 'application/pdf'}));
                    });
                    done({data: data});
                } catch (error) {
                    done({error: error.message});
                }
            })();
        """)
    finally:
        driver.switch_to.default_content()
    if result.get('error'):
        raise ValueError(f"Sefton PDF download failed: {result['error']}. Try viewing the report on the Sefton portal.")

    pdf_data = base64.b64decode(result['data'], validate=True)
    if not pdf_data.startswith(b'%PDF-'):
        raise ValueError('Sefton viewer returned non-PDF data. Try viewing the report on the Sefton portal.')

    filename = os.path.join(settings.MEDIA_REMITTANCE, SEFTON_PDF_FILENAME)
    with open(filename, 'wb') as pdf_file:
        pdf_file.write(pdf_data)
    return filename

def check_for_new_sefton_action_items(driver, cutoff_time=None):
    cutoff_time = global_variables.load().last_action_item_downloaded_at
    
    driver.get(base_url+'actionsandchangerequests.aspx')
    action_table = driver.find_element(By.ID, "ContentPlaceHolderMain_actionsList_gridViewActions")
    action_ids = []
    for row in action_table.find_elements(By.XPATH, ".//tr[td]"):
        timestamp_str = row.find_element(By.XPATH, "./td[2]").text.strip()
        timestamp = timezone.make_aware(datetime.strptime(timestamp_str, "%d/%m/%Y %H:%M"), SEFTON_TIMEZONE)
        if timestamp > cutoff_time:
            id_element = row.find_element(By.XPATH, ".//a[contains(@href, 'actiondetails.aspx?action=')]")
            action_ids.append(id_element.get_attribute("href").split("action=")[1].split("&")[0])

    return [extract_sefton_action_item(driver, action_id) for action_id in action_ids]

def extract_sefton_action_item(driver, action_id):
    driver.get(base_url+f'actiondetails.aspx?action={action_id}')
    action = driver.find_element(By.ID, 'actionbackground')

    title = action.find_element(By.CSS_SELECTOR, "p.actiontitle").text.strip()
    relates_to = action.find_element(By.CSS_SELECTOR, "p.actionrelatedentity").text.strip()

    conversation = []
    for post in action.find_elements(By.CSS_SELECTOR, "div.actionpost"):
        info_text = post.find_element(By.CSS_SELECTOR, "p.actionpost-details-info b").text.strip()
        day, month, year, time, sender = info_text.split(maxsplit=4)
        sent_at = timezone.make_aware(datetime.strptime(f"{day} {month} {year} {time}", "%d %b %Y %H:%M"), SEFTON_TIMEZONE)
        message = post.find_element(By.CSS_SELECTOR,"p.actionpost-details-text").text.strip()
        conversation.append({'sender': sender, 'sent_at': sent_at.isoformat(), 'message': message})

    return action_id, {"title": title, "relates_to": relates_to, "last_post_at": last_post_at(conversation), "conversation": conversation}

def last_post_at(conversation):
    sent_times = [parse_datetime(post['sent_at']) for post in conversation if post.get('sent_at')]
    sent_times = [sent_at for sent_at in sent_times if sent_at is not None]
    if sent_times:
        return max(sent_times)
    return None

def filter_options(option, min_date, max_date):
    keep = True
    end_date = datetime.strptime(option.text.split(' - ')[1], '%d/%m/%Y').date()
    if min_date:
        keep = keep and end_date >= min_date
    if max_date:
        keep = keep and end_date <= max_date
    return keep

def update_password_from_webpage(driver, password):
    new_password = generate_new_password()

    current_password_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_tbCurrent')
    current_password_field.send_keys(password)
    new_password_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_tbNewPassword')
    new_password_field.send_keys(new_password)
    confirm_password_field = driver.find_element(By.ID, 'ContentPlaceHolderMain_tbConfirm')
    confirm_password_field.send_keys(new_password)

    submit_button = driver.find_element(By.ID, 'ContentPlaceHolderMain_btnOK')
    submit_button.click()

    return new_password

def generate_new_password():
    symbols = ['*', '%', '$','!',',','?','.','(',')']
    new_password = ''
    for _ in range(16):
        n=secrets.choice([1,2,3,4,5,6])
        if n==1 or n==2:
            new_password += secrets.choice(string.ascii_lowercase)
        if n==3 or n==4:
            new_password += secrets.choice(string.ascii_uppercase)
        if n==5:
            new_password += secrets.choice(string.digits)
        if n==6:
            new_password += secrets.choice(symbols)
    
    #Update Sefton_login_details.json file with new password
    SEFTON_LOGIN_DETAILS = sefton_login_details.objects.get(id=1)
    SEFTON_LOGIN_DETAILS.password = new_password
    SEFTON_LOGIN_DETAILS.save()

    return new_password

if __name__ == "__main__":
    get_latest_action_items()
    # get_remittance_advice()
    # get_historical_remittance_advice(date(2017,12,31), date(2022,1,1))
