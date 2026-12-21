"""What extract_stock returns next to the 0/1/2 of extract_stock_status (PRI-1585)."""
import pytest

from pricemind_extraction.extractors.default import STOCK_TEXT_MAX_LENGTH, DefaultExtractor, StockResult, clean_stock_text
from pricemind_extraction.selector import Selector

TEXT = {'type': 'css', 'query': '.stock::text'}
LISTS = {'in_stock': ['На склад', 'По заявка'], 'out_of_stock': ['Изчерпан']}
BUY_BUTTON = {'type': 'css', 'query': 'button.buy::text'}


def extract(mocker, html, query):
    logger = mocker.MagicMock()
    extractor = DefaultExtractor(Selector(f'<html><body>{html}</body></html>'), logger)
    result = extractor.extract_stock(query)
    status = extractor.extract_stock_status(query)
    assert status == result.status and type(status) is int
    return result


def stock(text):
    return f'<div class="stock">{text}</div>'


@pytest.mark.parametrize('html, query, expected', [
    # text
    (stock('По заявка'), {**TEXT, **LISTS, 'default': 2}, (1, 'По заявка', 'text')),
    (stock(' Изчерпан \n  продукт '), {**TEXT, **LISTS}, (0, 'Изчерпан продукт', 'text')),
    # schema.org, as a URL and as a bare value
    ('<link class="stock" href="https://schema.org/InStock">',
     {'type': 'css', 'query': '.stock::attr(href)', 'in_stock': 'InStock'}, (1, 'https://schema.org/InStock', 'schema_org')),
    (stock('OutOfStock'), {**TEXT, 'in_stock': 'InStock', 'out_of_stock': 'OutOfStock'}, (0, 'OutOfStock', 'schema_org')),
    # text on neither list: the text is still returned, via says what decided instead
    (stock('До 20 работни дни'), {**TEXT, **LISTS, 'default': 2}, (2, 'До 20 работни дни', 'default')),
    (stock('До 20 работни дни'), {**TEXT, **LISTS}, (2, 'До 20 работни дни', 'default')),
    (stock('До 20 работни дни') + '<button class="buy">Купи</button>', {**TEXT, **LISTS, 'buy_button': BUY_BUTTON},
     (1, 'До 20 работни дни', 'buy_button')),
    # buy button
    ('<button class="buy">Купи</button>', {'buy_button': BUY_BUTTON}, (1, None, 'buy_button')),
    ('', {'buy_button': BUY_BUTTON}, (0, None, 'buy_button')),
    # a configured default outranks the buy button
    ('<button class="buy">Купи</button>', {'buy_button': BUY_BUTTON, 'default': 2}, (2, None, 'default')),
    # nothing on the page: the configured default is never reported as the shop's text
    ('', {**TEXT, **LISTS, 'default': 2}, (2, None, 'default')),
    ('', {**TEXT, **LISTS, 'default': 0}, (0, None, 'default')),
    ('', {**TEXT, 'in_stock': 'InStock', 'out_of_stock': 'OutOfStock', 'default': 'OutOfStock'}, (0, None, 'default')),
    ('', {**TEXT, **LISTS, 'default': 'доставка'}, (2, None, 'default')),
    # ... but the same words on the page are
    (stock('OutOfStock'), {**TEXT, 'out_of_stock': 'OutOfStock', 'default': 'OutOfStock'}, (0, 'OutOfStock', 'schema_org')),
    # regex that matches nothing falls back to the default
    (stock('foo'), {**TEXT, **LISTS, 'regex': r'(\d+)', 'default': 1}, (1, None, 'default')),
    # no selector
    ('', None, (2, None, 'default')),
    ('', {}, (2, None, 'default')),
    ('', {'default': 1}, (1, None, 'default')),
    ('', {'default': '0'}, (0, None, 'default')),
])
def test_extract_stock(mocker, html, query, expected):
    assert extract(mocker, html, query) == StockResult(*expected)


def test_element_selector_returns_its_text(mocker):
    # inex-bg.com: the selector has no ::text, so it returns an element.
    html = '<div class="availability"><i class="icon"></i> По\n <b>заявка</b></div>'
    result = extract(mocker, html, {'type': 'css', 'query': '.availability', 'in_stock': ['заявка'], 'default': 2})
    assert result == (1, 'По заявка', 'text')


def test_js_value(mocker):
    js = {'js': {'type': 'css', 'query': 'script::text'}, 'type': 'js', 'query': 'offer.available', 'in_stock': True}
    result = extract(mocker, '<script>{"offer": {"available": true}}</script>', js)
    assert result == (1, 'true', 'text')


def test_text_is_capped(mocker):
    result = extract(mocker, stock('На склад ' + 'x' * 2000), {**TEXT, **LISTS})
    assert (result.status, len(result.text)) == (1, STOCK_TEXT_MAX_LENGTH)


def test_clean_stock_text_is_storable():
    assert clean_stock_text('На склад\x00 \ud83d!') == 'На склад !'
    assert clean_stock_text(' \x00 ') is None
    assert clean_stock_text(None) is None


def test_several_texts_or_a_missing_element_keep_the_initial_status(mocker):
    assert extract(mocker, stock('На склад') + stock('Изчерпан'), {**TEXT, **LISTS}) == (2, None, 'default')
    assert extract(mocker, '', {**TEXT, **LISTS}) == (2, None, 'default')
