import base64
import datetime
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from selenium.common.exceptions import TimeoutException

from backend.get_santander_data import not_interested
from backend.get_sefton_data import SEFTON_PDF_FILENAME, download_sefton_pdf
from backend.payments import (
    combine_with_local_excel_file,
    match_payments_to_resident,
    normalize_payment_filters,
)
from main.models import global_variables, payment, resident


class SeftonReportDownloadTests(SimpleTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.settings_override = self.settings(MEDIA_REMITTANCE=Path(self.directory.name))
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.driver = Mock()
        self.driver.execute_script.return_value = True
        self.filename = Path(self.directory.name) / SEFTON_PDF_FILENAME

    def test_loaded_pdf_is_saved_from_the_report_frame(self):
        pdf_data = b'%PDF-1.7\nSynthetic report\n%%EOF'
        self.driver.execute_async_script.return_value = {
            'data': base64.b64encode(pdf_data).decode('ascii'),
        }

        filename = download_sefton_pdf(self.driver)

        self.assertEqual(Path(filename), self.filename)
        self.assertEqual(self.filename.read_bytes(), pdf_data)
        self.driver.switch_to.frame.assert_called_once()
        self.driver.switch_to.default_content.assert_called_once_with()
        self.driver.get.assert_not_called()

    def test_viewer_error_is_reported_without_overwriting_an_existing_pdf(self):
        self.filename.write_bytes(b'%PDF-1.7\nPrevious report')
        self.driver.execute_async_script.return_value = {'error': 'Could not read loaded PDF'}

        with self.assertRaisesRegex(ValueError, 'Sefton PDF download failed: Could not read loaded PDF'):
            download_sefton_pdf(self.driver)

        self.assertEqual(self.filename.read_bytes(), b'%PDF-1.7\nPrevious report')
        self.driver.switch_to.default_content.assert_called_once_with()

    def test_script_timeout_restores_the_outer_page_without_saving_a_file(self):
        self.driver.execute_async_script.side_effect = TimeoutException('PDF data did not finish loading')

        with self.assertRaises(TimeoutException):
            download_sefton_pdf(self.driver)

        self.assertFalse(self.filename.exists())
        self.driver.switch_to.default_content.assert_called_once_with()

    def test_html_error_or_login_page_is_not_saved_as_pdf(self):
        self.driver.execute_async_script.return_value = {
            'data': base64.b64encode(b'<html>Login required</html>').decode('ascii'),
        }

        with self.assertRaisesRegex(ValueError, 'non-PDF data'):
            download_sefton_pdf(self.driver)

        self.assertFalse(self.filename.exists())


class PaymentUpdateErrorTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(username='payment-test'))
        self.variables = global_variables.load()
        self.variables.last_bank_statement_downloaded_at = timezone.now()
        self.variables.save()

    @patch('backend.payments.format_and_combine_downloaded_files')
    @patch('backend.payments.pd.read_excel')
    @patch('backend.get_santander_data.navigate_to_download_page')
    @patch('backend.get_santander_data.log_in', side_effect=not_interested)
    @patch('backend.get_santander_data.WebDriverWait')
    @patch('backend.get_santander_data.webdriver.Chrome')
    @patch('backend.get_santander_data.Service')
    @patch('backend.get_santander_data.ChromeDriverManager')
    def test_unrecognised_redirect_returns_to_payments_with_error(
        self, driver_manager, service, chrome, wait, login, navigate, read_excel, combine,
    ):
        driver_manager.return_value.install.return_value = '/tmp/mock-chromedriver'
        wait.return_value.until.side_effect = TimeoutException('Redirect link missing')
        read_excel.return_value = pd.DataFrame([{'Date': '08/07/2026'}])

        response = self.client.post('/payments/', {'form_type': 'Update payments'}, follow=True)

        self.assertRedirects(response, '/payments/')
        self.assertContains(response, 'Payment update failed: Unrecognised redirect link')
        self.assertContains(response, 'alert alert-danger')
        self.assertContains(response, 'spinner-border spinner-border-sm d-none')
        self.assertContains(response, '<span id="updatePaymentsButtonText">Update payments</span>')
        self.assertNotIn('new_payments', self.client.session)
        navigate.assert_not_called()
        combine.assert_not_called()
        chrome.return_value.quit.assert_called_once_with()
        self.assert_download_time_unchanged()

    def test_statement_processing_errors_return_to_payments_without_recording_success(self):
        for stage, error in (
            ('format_and_combine_downloaded_files', ValueError('No downloaded statement files were found')),
            ('check_santander_file_consistent', ValueError('Statement balances do not match')),
        ):
            with self.subTest(stage=stage), \
                    patch('backend.payments.pd.read_excel') as read_excel, \
                    patch('backend.payments.scrape_santander_bank_statements'), \
                    patch('backend.payments.format_and_combine_downloaded_files'), \
                    patch('backend.payments.combine_with_local_excel_file') as combine, \
                    patch(f'backend.payments.{stage}', side_effect=error), \
                    patch('backend.payments.get_new_payments') as get_new_payments:
                read_excel.return_value = pd.DataFrame([{'Date': '08/07/2026'}])
                combine.return_value = Mock()

                response = self.client.post('/payments/', {'form_type': 'Update payments'}, follow=True)

                self.assertRedirects(response, '/payments/')
                self.assertContains(response, f'Payment update failed: {error}')
                combine.return_value.to_excel.assert_not_called()
                get_new_payments.assert_not_called()
                self.assert_download_time_unchanged()

    def assert_download_time_unchanged(self):
        self.assertEqual(
            global_variables.load().last_bank_statement_downloaded_at,
            self.variables.last_bank_statement_downloaded_at,
        )


class PaymentUpdateSuccessTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user(username='payment-success-test'))

    @patch('main.views.update_payments')
    def test_success_saves_results_in_session_and_redirects(self, update_payments):
        update_payments.return_value = pd.DataFrame([{
            'id': float('nan'),
            'Resident_id': float('nan'),
            'type': float('nan'),
            'date': datetime.date(2026, 11, 7),
            'description': 'TEST PAYMENT',
            'amount': 12345,
        }])

        response = self.client.post('/payments/', {'form_type': 'Update payments'}, follow=True)

        self.assertRedirects(response, '/payments/new/')
        self.assertContains(response, 'TEST PAYMENT')
        self.assertContains(response, '07/11/2026')
        self.assertContains(response, '£123.45')
        self.assertEqual(self.client.session['new_payments'], [{
            'date': '07/11/2026',
            'description': 'TEST PAYMENT',
            'amount': '£123.45',
        }])
        update_payments.assert_called_once_with()

    @patch('main.views.update_payments')
    def test_no_new_payments_clears_previous_results_and_redirects(self, update_payments):
        session = self.client.session
        session['new_payments'] = [{'description': 'PREVIOUS PAYMENT'}]
        session.save()
        update_payments.return_value = pd.DataFrame(columns=['date', 'description', 'amount'])

        response = self.client.post('/payments/', {'form_type': 'Update payments'}, follow=True)

        self.assertRedirects(response, '/payments/new/')
        self.assertContains(response, 'No new payments.')
        self.assertNotContains(response, 'PREVIOUS PAYMENT')
        self.assertEqual(self.client.session['new_payments'], [])


class SantanderFileMergeTests(SimpleTestCase):
    def test_replaces_local_rows_from_download_start_date(self):
        local_payments = pd.DataFrame([
            {
                'Date': '08/07/2026',
                'Description': 'STALE TRANSACTION',
                'Money in': '£ 10.00',
                'Money Out': None,
                'Balance': '£ 110.00',
            },
            {
                'Date': '07/07/2026',
                'Description': 'OLDER TRANSACTION',
                'Money in': '£ 100.00',
                'Money Out': None,
                'Balance': '£ 100.00',
            },
        ])
        downloaded_payments = pd.DataFrame([
            {
                'Date': '08/07/2026',
                'Description': 'REPLACEMENT TRANSACTION',
                'Money in': '£ 20.00',
                'Money Out': None,
                'Balance': '£ 120.00',
            },
        ])

        combined_payments = combine_with_local_excel_file(
            local_payments,
            downloaded_payments,
            datetime.date(2026, 7, 8),
        )

        expected_payments = pd.concat(
            [downloaded_payments, local_payments.iloc[[1]]],
            ignore_index=True,
        )
        pd.testing.assert_frame_equal(combined_payments, expected_payments)


class PaymentFilterTests(TestCase):
    def test_normalize_payment_filters_treats_none_as_empty(self):
        self.assertEqual(normalize_payment_filters(None), [])

    def test_normalize_payment_filters_splits_semicolon_separated_filters(self):
        self.assertEqual(
            normalize_payment_filters(' Alice Smith ;   BOB JONES;  '),
            ['Alice Smith', 'BOB JONES'],
        )

    def test_filter_matches_unmatched_payment_to_resident(self):
        res = resident.objects.create(title='Mr', first='Arthur', last='Test')
        payment_ = payment.objects.create(
            date=datetime.date(2026, 6, 1),
            description='FASTER PAYMENTS RECEIPT ARTHUR TEST',
            amount=12345,
            type=payment.santander,
        )

        match_payments_to_resident(res.id, 'ARTHUR TEST', res.name, verbose=False)

        payment_.refresh_from_db()
        self.assertEqual(payment_.Resident, res)

    def test_filter_raises_if_matching_payment_belongs_to_another_resident(self):
        existing_resident = resident.objects.create(title='Mrs', first='Bella', last='Existing')
        new_resident = resident.objects.create(title='Mr', first='Charlie', last='New')
        payment_ = payment.objects.create(
            Resident=existing_resident,
            date=datetime.date(2026, 6, 1),
            description='FASTER PAYMENTS RECEIPT BELLA EXISTING',
            amount=12345,
            type=payment.santander,
        )

        with self.assertRaises(ValueError):
            match_payments_to_resident(new_resident.id, 'BELLA EXISTING', new_resident.name, verbose=False)

        payment_.refresh_from_db()
        self.assertEqual(payment_.Resident, existing_resident)
