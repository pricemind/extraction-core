import html
import re
import warnings
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urljoin, quote, urlparse, urlunparse, unquote
from itertools import chain
from abc import ABC, abstractmethod
from typing import Callable, List, NamedTuple, Tuple, Union, Optional

# RFC 3986 path-safe characters that should not be percent-encoded
# unreserved = ALPHA / DIGIT / "-" / "." / "_" / "~"
# sub-delims = "!" / "$" / "&" / "'" / "(" / ")" / "*" / "+" / "," / ";" / "="
# pchar = unreserved / pct-encoded / sub-delims / ":" / "@"
# path = *( "/" / pchar )
RFC_3986_PATH_SAFE = "/:@!$&'()*+,;=-._~"

from parsel import SelectorList
from price_parser import Price, parse_price
from scutils.log_factory import LogObject
from slugify import slugify
from bs4 import BeautifulSoup

from pricemind_extraction.selector import (
    JsSelector,
    PriceSelector,
    SelectCollectionQuery,
    SelectQuery,
    Selector,
    StatusQuery,
    StockStatusQuery,
    UrlQuery,
)


# How a stock value was found (StockResult.via).
STOCK_VIA_TEXT = 'text'  # the text on the page matched in_stock / out_of_stock
STOCK_VIA_SCHEMA_ORG = 'schema_org'  # same, and the text is a schema.org ItemAvailability value
STOCK_VIA_BUY_BUTTON = 'buy_button'  # no text matched, the buy button decided
STOCK_VIA_DEFAULT = 'default'  # nothing on the page decided: the configured or built-in default

# A selector may point at a whole block (or the page body); keep what is needed to recognise a wording.
STOCK_TEXT_MAX_LENGTH = 500

_SCHEMA_ORG_AVAILABILITY = re.compile(
    r'(?:https?://(?:www\.)?schema\.org/)?'
    r'(?:BackOrder|Discontinued|InStock|InStoreOnly|LimitedAvailability|MadeToOrder|OnlineOnly|OutOfStock|PreOrder|'
    r'PreSale|Reserved|SoldOut)',
    re.IGNORECASE)
_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')


class StockResult(NamedTuple):
    """
    status: 0 out of stock, 1 in stock, 2 unknown.
    text: what the page says about stock, None when the selector found nothing. It is also set when it matched neither
          list; then ``via`` names what decided the status instead.
    via: one of the STOCK_VIA_* values.
    """
    status: int
    text: Optional[str]
    via: str


def clean_stock_text(text: Optional[str]) -> Optional[str]:
    """One line, capped, storable in PostgreSQL (no control characters, no lone surrogates). extract_str has already
    dropped the tags. None when nothing is left."""
    if not text:
        return None
    text = _CONTROL_CHARS.sub(' ', text).encode('utf-8', 'ignore').decode('utf-8')
    return ' '.join(text.split())[:STOCK_TEXT_MAX_LENGTH].strip() or None


class IExtractor(ABC):
    selector: Selector

    @abstractmethod
    def select(self, query: Union[SelectQuery, None]) -> SelectorList[Union[Selector, JsSelector]]:
        pass

    @abstractmethod
    def get_selector(self, query: Union[SelectQuery, None]) -> Union[Selector, JsSelector]:
        pass

    @abstractmethod
    def extract_exists(self, paths: [SelectQuery, List[SelectQuery], SelectCollectionQuery]) -> bool:
        pass

    @abstractmethod
    def extract_str(self, paths: [SelectQuery, List[SelectQuery], SelectCollectionQuery, None],
                    should_strip: bool = True) -> Union[str, List[str], None]:
        pass

    @abstractmethod
    def extract_str_agg(self, paths: [SelectQuery, List[SelectQuery], SelectCollectionQuery, None],
                        should_strip: bool = True, separator: str = " ") -> Union[str, None]:
        pass

    @abstractmethod
    def extract_url(self, paths: [UrlQuery, List[UrlQuery], SelectCollectionQuery], base_url: str) -> Union[
        str, List[str], None]:
        pass

    @abstractmethod
    def extract_categories(self, path: [SelectQuery, List[SelectQuery], None, SelectCollectionQuery]) -> [List[str], None]:
        pass

    @abstractmethod
    def extract_price(self, paths: [PriceSelector, List[PriceSelector], None]) -> [Price, None]:
        pass

    @abstractmethod
    def extract_special_price(self, paths: [SelectQuery, List[SelectQuery]], original_price: Price) -> Price:
        pass

    @abstractmethod
    def extract_stock_status(self, stock_status_query: Optional[StockStatusQuery]) -> int:
        pass

    @abstractmethod
    def extract_status(self, stock_status_query: StatusQuery) -> int:
        pass

    @abstractmethod
    def clean(self):
        pass


class DefaultExtractor(IExtractor):
    selector: Selector
    listing_selector: Optional[Selector]
    local_selector: Optional[Selector]
    logger: LogObject
    _js_selectors: dict[str, JsSelector]

    def __init__(self, selector: Selector, logger, local_selector: Union[Selector, None] = None,
                 listing_selector: Union[Selector, None] = None):
        self.local_selector = local_selector
        self.listing_selector = listing_selector
        self.selector = selector
        self.logger = logger
        self._js_selectors = {}

    def select(self, query: Union[SelectQuery, None]) -> SelectorList[Union[Selector, JsSelector]]:
        return self.get_selector(query).select(query)

    def extract_exists(self, paths: [SelectQuery, List[SelectQuery], SelectCollectionQuery]) -> bool:
        """
        Pure selector-based existence check - determines if any selector finds actual content.
        
        This method is "pure" in that it only looks for real content via selectors:
        - Returns True only if a selector query finds actual data on the page
        - Returns False if selectors find None, empty strings, or no matches
        - Does NOT consider 'default' values when determining existence
        - Processes multiple selectors with OR logic (any selector finding content = True)
        
        Args:
            paths: Can be a single SelectQuery, list of SelectQuery, or SelectCollectionQuery
            
        Returns:
            bool: True if any selector finds actual content, False otherwise
            
        Examples:
            - Selector finds text "Available" -> True
            - Selector finds empty string "" -> False  
            - Selector finds None -> False
            - Selector with {'default': '1'} but no 'query' -> False
            - Multiple selectors where any one finds content -> True
        """
        # Normalize input: convert single selector or SelectCollectionQuery to list format
        if not isinstance(paths, list) and not isinstance(paths, SelectCollectionQuery):
            query = [paths]  # Single SelectQuery -> [SelectQuery]
        elif isinstance(paths, SelectCollectionQuery):
            query = paths.selectors  # Extract selectors from collection
        else:
            query = paths  # Already a list
            
        # Check each selector for actual content (OR logic: any selector with content = True)
        for q in query:
            try:
                selector = self.get_selector(q)
                result = selector.select(q).get()  # Execute the selector query
            except ValueError as e:
                raise ValueError(
                    f"extract_exists failed for selector config {q!r}: {e}"
                ) from e
            
            # Float values are always considered as existing content
            if isinstance(result, float):
                return True
                
            # Check if we have actual content (not None and not empty)
            if result is not None and len(str(result)) > 0:
                return True
                
        # No selector found any content
        return False

    def extract_str(
            self,
            paths: [SelectQuery, List[SelectQuery], SelectCollectionQuery, None],
            should_strip: bool = True
    ) -> Union[str, List[str], None]:
        """
        :param should_strip:
        :param paths:
        :return:
        """
        if paths is None:
            return None

        result = self._extract(paths, self._regex_extract, should_strip)

        if isinstance(result, bool):
            result = str(result).lower()
        elif not isinstance(result, list):
            result = str(result)

        res_len = len(result)
        if res_len == 0:
            return None

        if isinstance(result, list) and res_len == 1:
            return result[0]

        return result

    def extract_str_agg(self,
                        paths: [SelectQuery, List[SelectQuery], SelectCollectionQuery, None],
                        should_strip: bool = True,
                        separator: str = " ") -> Union[str, None]:
        s = self.extract_str(paths, should_strip)
        if isinstance(s, list):
            return separator.join(s)
        return s

    def extract_url(self, paths: Union[UrlQuery, List[UrlQuery], SelectCollectionQuery], base_url: str) -> Union[
        str, List[str], None]:
        """
        Extracts and processes URLs from the given paths.

        :param paths: The URL paths to process. Can be a single path, a list of paths, or a collection query.
                      Each path can be a string or a dictionary containing an 'encode_path' key.
        :param base_url: The base URL to use for relative URLs.
        :return: A processed URL or a list of processed URLs.
        """

        def process_url(url: str, encode_path: bool) -> str:
            """
            Processes a single URL, handling path encoding and absolute/relative URLs.

            :param url: The URL to process.
            :param encode_path: If True, URL-encode the path of the URL.
            :return: The processed URL as a string.
            """
            # Parse the input URL
            parsed = urlparse(url)

            # Decode the path to handle spaces and special characters
            decoded_path = unquote(parsed.path.strip())

            # Conditionally encode the path
            if encode_path:
                encoded_path = quote(decoded_path, safe=RFC_3986_PATH_SAFE)
            else:
                encoded_path = decoded_path

            # Reconstruct the URL with the (possibly encoded) path
            reconstructed_url = urlunparse(parsed._replace(path=encoded_path))

            # Check if the URL is absolute
            if parsed.scheme and parsed.netloc:
                return str(reconstructed_url)
            else:
                # Join the base URL with the reconstructed URL if it's a relative URL
                return urljoin(base_url, str(reconstructed_url))

        # Extract URLs from the paths without stripping them
        urls = self.extract_str(paths)

        encode_path = True

        if isinstance(paths, list):
            # Make encode path false if it is false in any of the paths
            # TODO: To fix this make the _extract method return the index of the user selector so that we
            for path in paths:
                if isinstance(path, dict):
                    encode_path = path.get('encode_path', True)
                else:
                    encode_path = True
                if not encode_path:
                    break
        elif isinstance(paths, dict):
            encode_path = paths.get('encode_path', True)

        # Handle cases where URLs are None or empty
        if urls is None:
            return ""
        if len(urls) == 0:
            return None

        # Process a list of URLs
        if isinstance(urls, list):
            processed_urls = []
            for url in urls:
                # Process the URL with the specified encode_path setting
                processed_urls.append(process_url(url, encode_path))
            return processed_urls

        # Process a single URL
        else:
            # Process the URL with the specified encode_path setting
            return process_url(urls, encode_path)

    def extract_categories(
            self,
            path: [SelectQuery, List[SelectQuery], None, SelectCollectionQuery]
    ) -> [List[str], None]:
        """
        Extracts categories
        :param path:
        :return:
        """
        if path:
            if isinstance(path, SelectCollectionQuery):
                strategy = path.strategy or 'first'
                results = []
                for p in path.selectors:
                    res = self.extract_categories(p)
                    if strategy == 'first' and res:
                        return res
                    if res:
                        results.append(res)
                if strategy == 'all':
                    return list(chain.from_iterable(results)) if results else None
                return None

            if isinstance(path, list):
                for p in path:
                    res = self.extract_categories(p)
                    if res:
                        return res
                return None

            result = list(map(strip, self.get_selector(path).select(path).getall()))
            return result if result else None

        return None

    def extract_price(self, paths: [PriceSelector, List[PriceSelector], None]) -> Optional[Price]:
        """
        Extracts price from passed selectors
        :param paths:
        :return:
        """
        if paths is None:
            return None
        price_str = self._extract(paths, self._regex_price_extract, False)

        return parse_price(str(price_str))

    def extract_special_price(self, paths: [SelectQuery, List[SelectQuery]], original_price: Price) -> Price:
        """
        Extracts special price and validates original
        deprecated
        :param paths:
        :param original_price:
        :return:
        :deprecated:
        """
        warnings.warn('This function is deprecated', DeprecationWarning)
        sp = self.extract_price(paths)
        # Special price is greater or equal which is incorrect
        if isinstance(sp.amount_float, (int, float)) and sp.amount_float >= original_price.amount_float:
            return Price.fromstring("")
        return sp

    def extract_stock_status(self, stock_status_query: Optional[StockStatusQuery]) -> int:
        return self.extract_stock(stock_status_query).status

    def extract_stock(self, stock_status_query: Optional[StockStatusQuery]) -> StockResult:
        """The stock status together with the text it was read from and how it was found."""
        if not stock_status_query:
            return StockResult(2, None, STOCK_VIA_DEFAULT)

        try:
            buy_button = self.extract_str(stock_status_query['buy_button'])
        except KeyError:
            buy_button = None

        initial_via = STOCK_VIA_DEFAULT
        if buy_button:
            initial_status = 1
            initial_via = STOCK_VIA_BUY_BUTTON
        elif 'buy_button' in stock_status_query:
            initial_status = 0
            initial_via = STOCK_VIA_BUY_BUTTON
        else:
            initial_status = 2

        if 'default' in stock_status_query:
            if isinstance(stock_status_query['default'], str) and stock_status_query['default'].isnumeric():
                initial_status = int(stock_status_query['default'])
                initial_via = STOCK_VIA_DEFAULT
            elif isinstance(stock_status_query['default'], int):
                initial_status = stock_status_query['default']
                initial_via = STOCK_VIA_DEFAULT

        if 'query' not in stock_status_query:
            stock_status_query = None
        try:
            status, raw_text, matched = self._match_status_from_query(
                stock_status_query, 'in_stock', 'out_of_stock', initial_status, longer_phrase_wins=True)
        except Exception:
            self.logger.error('Failed to extract stock status as of exception', exc_info=True)
            return StockResult(initial_status, None, initial_via)

        text = clean_stock_text(raw_text)
        if not matched:
            via = initial_via
        elif raw_text is None:
            via = STOCK_VIA_DEFAULT  # the configured default was looked up in the lists, not the page
        elif text and _SCHEMA_ORG_AVAILABILITY.fullmatch(text):
            via = STOCK_VIA_SCHEMA_ORG
        else:
            via = STOCK_VIA_TEXT
        return StockResult(status, text, via)

    def extract_status(self, stock_status_query: StatusQuery) -> int:
        return self._extract_status_from_query(stock_status_query, 'enabled', 'disabled', 1)

    from typing import Optional, Union, List

    def _extract_status_from_query(self, query: Optional[dict], positive_key: str, negative_key: str,
                                   initial_status: int) -> int:
        return self._match_status_from_query(query, positive_key, negative_key, initial_status)[0]

    def _match_status_from_query(self, query: Optional[dict], positive_key: str, negative_key: str,
                                 initial_status: int, longer_phrase_wins: bool = False) -> Tuple[int, Optional[str], bool]:
        """
        :param longer_phrase_wins: a positive phrase found only inside a longer negative phrase does not count, so
                 in_stock "Наличен" does not beat out_of_stock "Не е наличен" on the text "Не е наличен". Without it
                 the positive list always wins when both lists match.
        :return: the status, the text the selector found on the page (None when it found nothing and the configured
                 default was used), and whether a positive / negative value matched
        """
        # Initialize the status with the given initial status
        status = initial_status
        page_text = None

        # Proceed only if the query is not None
        if query:
            # Initialize a flag for missing stock status element
            missing_stock_status_element = False

            # Extract only the selector part from the query for extraction
            # The query contains both the selector keys and status configuration keys
            selector_keys = {'query', 'type', 'js', 'scope', 'regex', 'regex_replace', 'default', 'encode_path'}
            selector_query = {k: v for k, v in query.items() if k in selector_keys}
            
            # Extract stock status as a string using only the selector part
            stock_status_str = self.extract_str(selector_query)

            if isinstance(stock_status_str, list):
                if len(stock_status_str) == 1:
                    stock_status_str = stock_status_str[0]
                elif len(stock_status_str) == 0:
                    stock_status_str = None
                else:
                    raise ValueError('Bad stock status string selector %s' % query)

                    # Set the missing flag if no stock status string is found
            if not stock_status_str:
                missing_stock_status_element = True
            elif not self._is_selector_default(selector_query, stock_status_str):
                page_text = stock_status_str

            # If stock status string is missing but default is provided, use the default
            if missing_stock_status_element and 'default' in query:
                stock_status_str = str(query['default'])

            # Function to check if the current status matches any status in the list or single status
            def check_status(status_list_or_value):
                # Convert single scalar value to list for uniform handling
                if not isinstance(status_list_or_value, list):
                    status_list_or_value = [status_list_or_value]

                # Iterate through the list and check if any value matches the current stock status
                for one_status in status_list_or_value:
                    if isinstance(one_status, str):
                        # Case for string comparison (ignoring case)
                        if one_status.lower() in stock_status_str.lower():
                            return True
                    elif isinstance(one_status, bool):
                        # Case for boolean comparison
                        if str(one_status).lower() == stock_status_str.lower():
                            return True
                    elif isinstance(one_status, (int, float)):
                        # Case for numeric comparison
                        try:
                            if float(one_status) == float(stock_status_str):
                                return True
                        except ValueError:
                            pass  # Ignore conversion error, proceed with next

                # No match found, return False
                return False

            # Check for positive conditions
            if positive_key in query and check_status(query[positive_key]):
                if not (longer_phrase_wins and negative_key in query and _only_inside_longer_phrases(
                        stock_status_str, query[positive_key], query[negative_key], check_status)):
                    return 1, page_text, True

            # Check for negative conditions
            if negative_key in query and check_status(query[negative_key]):
                return 0, page_text, True

        return status, page_text, False

    def _is_selector_default(self, query: dict, value: str) -> bool:
        """Whether extract_str returned the selector's own ``default`` because nothing on the page matched it."""
        if 'default' not in query or value.lower() != strip(str(query['default'])).lower():
            return False
        return 'query' not in query or not self.get_selector(query).select(query).getall()

    def _extract(self,
                 selectors: Union[
                     SelectQuery, PriceSelector, List[Union[SelectQuery, PriceSelector]], SelectCollectionQuery
                 ],
                 callback: Callable[[Selector, Union[SelectQuery, PriceSelector]], any],
                 should_strip: bool = True) -> Union[str, float, int, List[Union[str, float, int]]]:
        """

        :param selectors:
        :param callback:
        :return:
        """
        strategy = 'first'
        selector_options = None
        if isinstance(selectors, SelectCollectionQuery):
            strategy = selectors.strategy
            try:
                selector_options = selectors.options
            except AttributeError:
                selector_options = None
            selectors = selectors.selectors

        if not isinstance(selectors, list):
            selectors = [selectors]

        results = [None] * len(selectors)
        i = 0
        for selector in selectors:
            default = selector.get('default', None)
            if default is not None and 'query' not in selector:
                return default
            try:
                result = callback(self.get_selector(selector), selector)
            except (ValueError, TypeError) as e:
                raise ValueError(
                    f"Extraction failed for selector [{i}/{len(selectors)}] "
                    f"type='{selector.get('type')}' query='{selector.get('query', '')}' "
                    f"scope='{selector.get('scope', '')}' "
                    f"js={'yes' if 'js' in selector else 'no'}: {e}"
                ) from e
            if isinstance(result, bool):
                result = str(result).lower()
            if isinstance(result, list):
                if should_strip:
                    result = list(map(lambda s: str(s).lower() if (isinstance(s, bool)) else strip(str(s)), result))
                results[i] = result
            elif isinstance(result, (str, float, int)):
                if should_strip and isinstance(result, str):
                    result = strip(result)
                results[i] = result
            if strategy == 'first' and result:
                break
            i += 1

        if strategy == 'all':
            # If the result is a list we need to flatten it to one level and make it unique, keeping source order
            if isinstance(results, list):
                return list(dict.fromkeys(chain.from_iterable(results)))
            return results
        elif strategy == 'concat':
            separator = selector_options['separator'] if (selector_options and 'separator' in selector_options) else '-'

            if isinstance(results, list):
                # Flatten the list, remove duplicates, and filter out None and empty strings
                flattened_results = chain.from_iterable(results)
                unique_results = dict.fromkeys(flattened_results)
                filtered_results = [item for item in unique_results if item not in (None, '')]
                return separator.join(filtered_results)
            else:
                # Filter out None and empty strings from results
                filtered_results = [item for item in results if item not in (None, '')]
                return separator.join(filtered_results)

            #     return separator.join(set(list(chain.from_iterable(results))))
            # return separator.join(results)

        else:
            try:
                return results[i] if results[i] else ""
            except IndexError:
                return ""

    @staticmethod
    def _regex_extract(selector: Selector, query: SelectQuery) -> Union[str, List[str]]:
        result = selector.select(query).getall()
        if len(result) == 0:
            return query.get('default', [])
        if 'regex' in query and len(query['regex']) > 0:
            if isinstance(result, list):
                result = list(filter(
                    lambda r: r is not None,
                    map(lambda r: r.group(1) if (r is not None) else None,
                        map(lambda r: re.search(query['regex'], r, re.MULTILINE), result))
                ))
            else:
                match = re.search(query['regex'], result)
                if match is not None:
                    result = match.group(1)
        if 'regex_replace' in query and len(query['regex_replace']) > 0:
            pattern = re.compile(query['regex_replace']['pattern'])
            replacement = query['regex_replace']['replacement']
            if isinstance(result, list):
                result = list(map(lambda r: re.sub(pattern, replacement, r), result))
            else:
                result = re.sub(pattern, replacement, result)

        return result

    def _regex_price_extract(self, selector: Selector, query: Union[PriceSelector, None]) -> str:
        if query is None:
            return ''

        # Check if the query is a ::text (css)
        if 'query' in query and '::text' in query['query']:
            price_str = selector.select(query).getall()
            price_str = ' '.join(price_str)
        else:
            price_str = selector.select(query).get()

        if 'amount' in query and price_str:
            sub_extractor = DefaultExtractor(selector=Selector(text=price_str),
                                             logger=self.logger)
            price = sub_extractor.extract_str(query['amount'])

            if 'currency' in query:
                currency = sub_extractor.extract_str(query['currency'])
                return '{} {}'.format(price, currency).strip()

            if 'format' in query:
                if query['format'] == 'int' and price is not None:
                    price = str(int(price) / 100)

            return price
        elif 'regex' in query and len(query['regex']) > 0 and price_str:
            price_str = re.sub('[\n\r\t]+', '', html.unescape(price_str))
            price_str = re.sub(r'\s+', ' ', price_str)
            p = re.compile(query['regex'], re.MULTILINE)
            m = p.search(price_str)
            if m is None:
                self.logger.warning(
                    'Cannot extract price. Price string is {}. Applied regex is {}'.format(price_str,
                                                                                           query['regex']))
                return ''
            g = m.groups()
            group_len = len(g)
            currency = ''
            if group_len in [2, 3]:
                if 'currency' in query:
                    currency = query['currency']
                    if group_len == 3 and currency != '':
                        m1 = re.sub(r'[\.,]', '', m[1])
                        m2 = re.sub(r'[\.,]', '', m[2])
                        m3 = re.sub(r'[\.,]', '', m[3])
                        return '{}{}.{} {}'.format(m1, m2, m3, currency).strip()
                elif group_len == 3:
                    currency = m[3]
                # remove dots and commas from the first part for the number
                m1 = re.sub(r'[\.,]', '', m[1])
                return '{}.{} {}'.format(m1, m[2], currency).strip()
            elif group_len == 1:
                if m[1] is None:
                    self.logger.warning(
                        'Cannot extract price due to missing value in first capturing group. Price string is {}. Applied regex is {}'.format(
                            price_str,
                            query['regex']))
                    return ''
                return re.sub(r'[\.,]', '', m[1])
            else:
                self.logger.warning(
                    'Cannot extract price expecting two or more groups. Price string is {}. Applied regex is {}'.format(
                        price_str,
                        query['regex']))
                return ''

        if 'format' in query:
            if query['format'] == 'int' and price_str is not None:
                price_str = str(int(price_str) / 100)

        if query.get('decimals') is not None:
            price_str = round_machine_number(price_str, query['decimals'])

        return price_str

    def get_selector(self, query: Union[SelectQuery, None]) -> Union[Selector, JsSelector]:
        if query is None:
            return self.selector

        if 'js' in query:
            k = slugify(query['js']['query'])
            if k in self._js_selectors:
                return self._js_selectors[k]
            js_data = self.select(query['js']).get()

            ld_json = query['js'].get('ldjson', False)
            transform = query['js'].get('transform', None)

            self._js_selectors[k] = JsSelector(js_input=js_data, ld_json=ld_json, transform=transform)
            return self._js_selectors[k]
        scope = query.get('scope', 'local')
        if scope == 'local' and self.local_selector:
            return self.local_selector
        if scope == 'listing' and self.listing_selector:
            return self.listing_selector

        return self.selector

    def clean(self):
        self._js_selectors = {}


def _only_inside_longer_phrases(text: str, positives, negatives, matches: Callable[[list], bool]) -> bool:
    """Whether every positive phrase found in ``text`` sits inside a longer negative phrase found there.

    "Не е в наличност" holds "В наличност" and "Indisponibil" holds "disponibil": when the shop lists both, the longer
    phrase is what the page says. A positive phrase that occurs anywhere on its own still wins, as before. Only string
    phrases are looked at; a positive bool or number that matches always wins, and so does an empty phrase.
    """
    positives = positives if isinstance(positives, list) else [positives]
    negatives = negatives if isinstance(negatives, list) else [negatives]
    lowered = text.lower()

    negative_spans = []
    for phrase in negatives:
        if isinstance(phrase, str) and phrase:
            phrase = phrase.lower()
            negative_spans.extend((start, start + len(phrase)) for start in _occurrences(lowered, phrase))

    for phrase in positives:
        if not isinstance(phrase, str):
            if matches([phrase]):
                return False
            continue
        if not phrase:
            return False
        phrase = phrase.lower()
        length = len(phrase)
        for start in _occurrences(lowered, phrase):
            end = start + length
            if not any(s <= start and end <= e and e - s > length for s, e in negative_spans):
                return False
    return True


def _occurrences(text: str, phrase: str):
    start = text.find(phrase)
    while start != -1:
        yield start
        start = text.find(phrase, start + 1)


_MACHINE_NUMBER = re.compile(r'^\s*-?\d+(?:\.\d+)?\s*$')


def round_machine_number(value, decimals: int):
    """
    Round a machine-formatted number (JSON number or "1234.5678" string) to a fixed
    number of decimals so price parsing cannot read a 3-digit fraction as a thousands group.
    Values that are not plain machine numbers are returned unchanged.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return value
    if isinstance(value, str) and not _MACHINE_NUMBER.match(value):
        return value
    try:
        places = Decimal(1).scaleb(-int(decimals))
        return str(Decimal(str(value).strip()).quantize(places, rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return value


def strip(s: str) -> str:
    stripped_str = strip_tags(s)
    # normalise new lines
    stripped_str = re.sub('[\n\r\t]+', '\n', stripped_str)
    return stripped_str


def strip_newline(s: str) -> str:
    return re.sub(r'[\n]+', '', s).strip()


def strip_tags(html: str) -> str:
    soup = BeautifulSoup(html, 'html.parser')
    text_elements = soup.find_all(text=True)
    extracted_text = '\n'.join(element.strip() for element in text_elements if element.strip())
    return extracted_text
