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


# Shop setups as they were on 2026-12-22 (amygdala.domain_configs, name `transformers`) and the texts their pages show.
BGHLAPETA = {'in_stock': ['Наличен'], 'out_of_stock': ['Не е наличен', 'Изчерпан'], 'default': 2}
DJI = {'in_stock': ['https://schema.org/InStock', 'http://schema.org/InStock', 'InStock', 'В наличност', 'Наличен'],
       'out_of_stock': ['https://schema.org/OutOfStock', 'http://schema.org/OutOfStock', 'OutOfStock', 'Не е наличен',
                        'Изчерпан', 'Очаква се']}
SPRINGFARMA = {'in_stock': ['în stoc', 'in stoc', 'disponibil', 'disponibil online'],
               'out_of_stock': ['stoc epuizat', 'indisponibil', 'nu este în stoc',
                                'Acest produs nu mai face parte din oferta noastră'], 'default': 2}
PROFIMASHINI = {'in_stock': ['В наличност', 'При запитване'], 'out_of_stock': 'Няма наличност', 'default': 2}
PROFI_BG = {'in_stock': 'Добави в', 'out_of_stock': '', 'default': 2}


@pytest.mark.parametrize('text, lists, expected', [
    # a positive phrase found only inside a longer negative phrase does not count (PRI-1585)
    ('Не е наличен', BGHLAPETA, 0),
    ('Продуктът не е наличен', DJI, 0),
    ('Indisponibil', SPRINGFARMA, 0),
    ('Не е в наличност', {'in_stock': ['В наличност'], 'out_of_stock': ['Не е в наличност']}, 0),
    ('Наличност: Не е в наличност', {**PROFIMASHINI, 'out_of_stock': ['Няма наличност', 'Не е в наличност']}, 0),
    # the positive phrase on its own is still in stock
    ('Наличен', BGHLAPETA, 1),
    ('В наличност', DJI, 1),
    ('în stoc', SPRINGFARMA, 1),
    ('Disponibil online', SPRINGFARMA, 1),
    ('Наличност: В наличност', {**PROFIMASHINI, 'out_of_stock': ['Няма наличност', 'Не е в наличност']}, 1),
    # ... also when the same text holds the negative phrase elsewhere: today's order decides
    ('Не е наличен онлайн, наличен в магазина', BGHLAPETA, 1),
    # a negative phrase inside a longer positive phrase: the positive one wins, as before
    ('Не е изчерпан', {'in_stock': ['Не е изчерпан'], 'out_of_stock': ['Изчерпан']}, 1),
    # the shop's lists do not hold the negative phrase: nothing changes, the setup must be fixed
    ('Наличност: Не е в наличност', PROFIMASHINI, 1),
    ('Няма достатъчно продукти в наличност', {'in_stock': 'В наличност', 'out_of_stock': 'OutOfStock'}, 1),
    # an empty negative phrase is in no text's way (profi.bg)
    ('Добави в количката', PROFI_BG, 1),
])
def test_longer_phrase_wins(mocker, text, lists, expected):
    assert extract(mocker, stock(text), {**TEXT, **lists}).status == expected


def test_a_matching_positive_value_that_is_not_text_always_wins(mocker):
    js = {'js': {'type': 'css', 'query': 'script::text'}, 'type': 'js', 'query': 'offer.available',
          'in_stock': [True, 'rue'], 'out_of_stock': ['true']}
    assert extract(mocker, '<script>{"offer": {"available": true}}</script>', js).status == 1


def test_enabled_disabled_keeps_the_positive_list_first(mocker):
    extractor = DefaultExtractor(Selector(f'<html><body>{stock("Не е наличен")}</body></html>'), mocker.MagicMock())
    assert extractor.extract_status({**TEXT, 'enabled': ['Наличен'], 'disabled': ['Не е наличен']}) == 1
