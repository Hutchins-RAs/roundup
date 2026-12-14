"""
NBER Working Papers scraper.

Since 12/08/2026 nber.org returns 403 to plain scripted requests (including
from GitHub Actions), so this scraper fetches NBER pages through the Firecrawl
API. Requires FIRECRAWL_API_KEY (GitHub secret in CI, .env file locally).

To keep Firecrawl usage low it makes one request for the listing, then one
request per paper that is not already in data/wp_ids.txt, to get the full
abstract and author list from the paper's own page. Papers already seen are
built from the listing alone (they get dropped as duplicates later anyway).
If a paper page fails, the listing's shorter abstract is used instead.
"""
import ast
import html
import json
import os
import re
import time

from bs4 import BeautifulSoup

from ..generic_scraper import GenericScraper
# from src.scraper.external_requests import request_json, request_soup  # nber.org blocks plain requests since 12/08/2026
# import requests  # nber.org blocks plain requests since 12/08/2026

_LISTING_URL = (
    'https://www.nber.org/api/v1/working_page_listing/contentType/'
    'working_paper/_/_/search?page=1&perPage=50'
)
_WP_IDS_FILEPATH = 'data/wp_ids.txt'
# Seconds to wait before each attempt at a paper's landing page
_RETRY_WAITS = (2, 20, 60)


class NBERScraper(GenericScraper):
    def __init__(self):
        super().__init__(source = 'NBER')
        # # Define generic headers to be used later in the class
        # self.headers = {
        #         'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.6261.112 Safari/537.36',
        #         'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
        #         'Cache-Control': 'no-cache',
        #         'Pragma': 'no-cache'
        # }

    # Public method which is called from outside the class.
    def fetch_data(self):
        '''
        Fetches NBER's working paper listing (JSON) through Firecrawl, then
        fetches the landing page of each paper not seen before to get its
        full abstract and author list.

        :return: A list of dictionaries containing Title, Author, Link,
        Abstract, Number and Date for each working paper entry
        :rtype: list
        '''
        api_key = os.getenv('FIRECRAWL_API_KEY')
        if not api_key:
            raise Exception('FIRECRAWL_API_KEY not set — NBER scraper skipped')

        from firecrawl import Firecrawl
        app = Firecrawl(api_key=api_key)

        listing = self._fetch_raw(app, _LISTING_URL)
        entries = self.parse_listing(listing)
        if not entries:
            raise Exception('NBER: listing returned no working papers')

        seen = self._load_seen_ids()
        data = []
        for entry in entries:
            if f'NBER{entry["Number"]}' not in seen:
                self._add_landing_page_details(app, entry)
            data.append(entry)

        return data

    def _add_landing_page_details(self, app, entry: dict):
        '''
        Replaces the listing's short abstract and author list with the ones
        from the paper's landing page. On 12/14/2026, 30 of 38 landing pages
        failed when requested back to back, so this pauses between requests
        and retries with longer waits (Firecrawl limits requests per minute).
        Keeps the listing values if every attempt fails.
        '''
        for attempt, wait in enumerate(_RETRY_WAITS):
            time.sleep(wait)
            try:
                page = self._fetch_raw(app, entry['Link'])
                abstract, author = self.parse_landing_page(page)
                if not abstract:
                    raise Exception('no abstract found on landing page')
                entry['Abstract'] = abstract
                if author:
                    entry['Author'] = author
                return
            except Exception as e:
                print(f'[NBER] landing page attempt {attempt + 1} of '
                      f'{len(_RETRY_WAITS)} failed for {entry["Link"]}: {e}')
        print(f'[NBER] using listing abstract for {entry["Link"]}')

    @staticmethod
    def _fetch_raw(app, url: str) -> str:
        '''Fetches a URL through Firecrawl and returns the raw response body.'''
        doc = app.scrape(url, formats=['rawHtml'], max_age=0)
        raw = getattr(doc, 'raw_html', None)
        status = getattr(getattr(doc, 'metadata', None), 'status_code', None)
        if not raw:
            raise Exception(f'Firecrawl returned no content for {url} (status {status})')
        if status and status != 200:
            raise Exception(f'Firecrawl got status {status} for {url}')
        return raw

    @staticmethod
    def _load_seen_ids() -> set:
        '''Loads the historic IDs, or an empty set if they can't be read.'''
        try:
            with open(_WP_IDS_FILEPATH, 'r') as file:
                return ast.literal_eval(file.read())
        except Exception as e:
            print(f'[NBER] could not load {_WP_IDS_FILEPATH}: {e}')
            return set()

    @staticmethod
    def parse_listing(raw: str) -> list:
        '''
        Parses the listing API response. Firecrawl may wrap the JSON in a
        <pre> tag, so this takes the text from the first { to the last }.
        '''
        body = raw[raw.find('{'):raw.rfind('}') + 1]
        try:
            results = json.loads(body)['results']
        except json.JSONDecodeError:
            results = json.loads(html.unescape(body))['results']

        data = []
        for el in results:
            try:
                url = el['url']
                if '/papers/w' not in url:
                    continue
                authors = [re.sub(r'<[^>]+>', '', a).strip() for a in el.get('authors') or []]
                data.append({
                    'Title': html.unescape(el['title']).strip(),
                    'Link': 'https://www.nber.org' + url,
                    'Date': el['displaydate'],
                    'Number': url.split('/papers/w')[1],
                    'Abstract': html.unescape(el.get('abstract') or '').strip(),
                    'Author': ', '.join(a for a in authors if a),
                })
            except Exception as e:
                print(f'[NBER] listing entry error: {e}')
        return data

    @staticmethod
    def parse_landing_page(raw: str):
        '''Returns (abstract, author) from a paper's landing page.'''
        soup = BeautifulSoup(raw, 'html.parser')

        abstract_el = soup.find('div', {'class': 'page-header__intro-inner'})
        abstract = abstract_el.text.strip() if abstract_el else ''

        author_el = soup.find('div', {'class': 'page-header__authors js-expandable-list'})
        # Use regex to replace any sequence of whitespace characters (space,
        # newline, etc.) with a single space
        author = re.sub(r'\s+', ' ', author_el.text.strip()) if author_el else ''

        return abstract, author

    # Previous version, which requested nber.org directly. Since 12/08/2026
    # nber.org returns 403 to these requests.
    # def fetch_data(self):
    #     '''
    #     Sends a GET request to the source's API and parses the JSON
    #     response to get title, link, date, and number for each working
    #     paper entry.
    #     A secondary GET request is made to each working paper's
    #     landing page and parsed using BeautifulSoup to extract working
    #     paper authors and abstracts.
    #
    #     :return: A list of dictionaries containing Title, Author, Link,
    #     Abstract, Number and Date for each working paper entry
    #     :rtype: list
    #     '''
    #     url = f'https://www.nber.org/api/v1/working_page_listing/contentType/working_paper/_/_/search?page=1&perPage=50&_={int(time.time())}'
    #     # Send request and parse JSON-formatted response
    #     response = request_json(method = 'GET',
    #                         url = url,
    #                         headers = self.headers)
    #     elements = response['results']
    #
    #     # Initialize `data`
    #     data = []
    #
    #     for el in elements:
    #         # Title
    #         title = el['title']
    #
    #         # Link
    #         link = 'https://www.nber.org' + el['url']
    #
    #         # Date
    #         date = el['displaydate']
    #
    #         # Number
    #         number = el['url'].split('/papers/w')[1]
    #
    #         # Visit each working paper's landing page to gather abstract
    #         # and author
    #         # Bundle the arguments together for requests module
    #         session_arguments = requests.Request(method='GET',
    #                                             url=link,
    #                                             headers=self.headers)
    #         # Send request and parse soup using BeautifulSoup
    #         landing_soup = request_soup(session_arguments)
    #
    #         # Abstract
    #         abstract = landing_soup.find('div', {'class': 'page-header__intro-inner'}).text.strip()
    #
    #         # Author
    #         raw_author_text = landing_soup.find('div', {'class': 'page-header__authors js-expandable-list'}).text.strip()
    #         # Use regex to replace any sequence of whitespace characters (space,
    #         # newline, etc.) with a single space
    #         clean_author_text = re.sub(r'\s+', ' ', raw_author_text)
    #
    #         # Append title, link, date, number, abstract, clean_author_text
    #         # to `data`
    #         data.append({
    #             'Title': title,
    #             'Link': link,
    #             'Date': date,
    #             'Number': number,
    #             'Abstract': abstract,
    #             'Author': clean_author_text
    #         })
    #
    #     return(data)
