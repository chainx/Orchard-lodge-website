"""Optional Firefox regression test: SEFTON_BROWSER_TESTS=1 manage.py test ..."""

import io
import os
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase
from pypdf import PdfWriter
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from backend.get_sefton_data import download_sefton_pdf


@skipUnless(os.environ.get('SEFTON_BROWSER_TESTS') == '1', 'Optional local Firefox test')
class SeftonLoadedPdfBrowserTests(SimpleTestCase):
    def test_pdf_can_be_saved_when_its_url_only_works_once(self):
        geckodriver = os.environ.get('SEFTON_GECKODRIVER_PATH') or shutil.which('geckodriver')
        if not geckodriver:
            self.skipTest('Set SEFTON_GECKODRIVER_PATH to an installed geckodriver')

        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buffer = io.BytesIO()
        writer.write(buffer)
        pdf_data = buffer.getvalue()
        pdf_requests = []

        class ReportHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/report.pdf':
                    pdf_requests.append(self.path)
                    if len(pdf_requests) > 1:
                        self.send_error(404)
                        return
                    body = pdf_data
                    content_type = 'application/pdf'
                elif self.path == '/':
                    body = (
                        b'<div id="ContentPlaceHolderMain_panelWebReportViewer">'
                        b'<iframe title="Report viewer" src="/report.pdf"></iframe></div>'
                    )
                    content_type = 'text/html'
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), ReportHandler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        options = Options()
        options.add_argument('--headless')
        options.set_preference('pdfjs.disabled', False)
        driver = webdriver.Firefox(options=options, service=Service(geckodriver))
        self.addCleanup(driver.quit)
        driver.get(f'http://127.0.0.1:{server.server_port}/')

        with tempfile.TemporaryDirectory() as directory, self.settings(MEDIA_REMITTANCE=Path(directory)):
            filename = download_sefton_pdf(driver)
            self.assertEqual(Path(filename).read_bytes(), pdf_data)

        self.assertEqual(len(pdf_requests), 1, 'Saving the loaded PDF must not request its URL again')
        self.assertEqual(driver.execute_script('return window === window.top;'), True)
