from __future__ import annotations

import unittest

from sales_list_import import SalesListError, SalesListItem, aggregate_items, parse_mercado_livre_text, parse_shopee_words, parse_tiktok_words


def word(text, x, top):
    return {"text": text, "x0": x, "x1": x + len(text) * 5, "top": top, "bottom": top + 10}


class SalesListParserTests(unittest.TestCase):
    def test_tiktok_uses_seller_sku_and_never_falls_back_to_sku(self):
        words = [
            word("SKU", 280, 10), word("Seller", 341, 10), word("SKU", 370, 10),
            word("Qty", 408, 10), word("Order", 455, 10), word("ID", 484, 10),
            word("Interno", 280, 30), word("Príncipe", 342, 30),
            word("2", 409, 30), word("123", 456, 30), word("Marinho", 342, 42),
        ]
        self.assertEqual(parse_tiktok_words(words), [(("123",), SalesListItem("Príncipe Marinho", 2))])
        with self.assertRaisesRegex(SalesListError, "Seller SKU vazio"):
            parse_tiktok_words([item for item in words if item["x0"] != 342])

    def test_tiktok_groups_multiple_order_ids_under_one_quantity(self):
        words = [
            word("Seller", 341, 10), word("SKU", 370, 10),
            word("Qty", 408, 10), word("Order", 455, 10), word("ID", 484, 10),
            word("Estampado", 342, 30), word("2", 409, 30), word("123", 456, 30),
            word("Bege - Marinho", 342, 42), word("124", 456, 43),
            word("Safári Verde", 342, 61), word("1", 409, 61), word("125", 456, 61),
        ]
        self.assertEqual(parse_tiktok_words(words), [
            (("123", "124"), SalesListItem("Estampado Bege - Marinho", 2)),
            (("125",), SalesListItem("Safári Verde", 1)),
        ])

    def test_shopee_uses_imaginary_quantity_to_sku_rows_and_joins_wrapped_sku(self):
        words = [
            word("Produto", 10, 10), word("Qnt", 100, 10), word("Variação", 160, 10), word("SKU", 300, 10),
            word("1", 100, 30), word("ignorado", 160, 30), word("caramelo", 300, 30), word("leão", 350, 30),
            word("2p", 300, 44),
            word("3", 100, 65), word("ignorado", 160, 65), word("marinho", 300, 65), word("2p", 355, 65),
        ]

        result = parse_shopee_words(words, 600, 800)

        self.assertEqual(result, [SalesListItem("caramelo leão 2p", 1), SalesListItem("marinho 2p", 3)])

    def test_mercado_livre_ignores_identification_product_and_buyer(self):
        text = """Identificação Produtos
ABC Produto que deve ser ignorado
Venda: 123 SKU:KIT-LEAO-4-P-BEGE
Nome do comprador Quantidade: 2
Cor: Bege
"""

        result = parse_mercado_livre_text(text)

        self.assertEqual(result, [SalesListItem("KIT-LEAO-4-P-BEGE", 2)])

    def test_repeated_sku_is_aggregated_ignoring_case_accents_and_extra_spaces(self):
        result = aggregate_items([SalesListItem("Saída  Verde", 2), SalesListItem("saida verde", 3)])
        self.assertEqual(result, [SalesListItem("Saída Verde", 5)])


if __name__ == "__main__":
    unittest.main()
