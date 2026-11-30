import unittest

from app.metrics import product_category, sales_product_categories


class SalesProductCategoriesTests(unittest.TestCase):
    def test_known_product_uses_clear_business_category(self):
        self.assertEqual(product_category("Свидетельство СПК"), "СПК")

    def test_inspection_and_periodicity_of_spk_stay_in_spk(self):
        self.assertEqual(product_category("ИК СПК"), "СПК")
        self.assertEqual(product_category("Периодика СПК"), "СПК")

    def test_all_attestation_services_are_combined(self):
        self.assertEqual(product_category("Аттестация генподряда"), "Аттестации")
        self.assertEqual(product_category("Подтверждение аттестата"), "Подтверждение аттестата")
        self.assertEqual(product_category("Аттестация специалиста"), "Аттестации")

    def test_iso_and_its_inspections_stay_in_management_systems(self):
        self.assertEqual(product_category("ИК ISO 9001"), "Системы менеджмента")
        self.assertEqual(product_category("ИК СУОТ ISO 45001"), "Системы менеджмента")
        self.assertEqual(product_category("ISO 9001"), "Системы менеджмента")
        self.assertEqual(product_category("ISO 45001"), "Системы менеджмента")

    def test_uncommon_product_stays_visible_by_its_bitrix_title(self):
        self.assertEqual(product_category("Разработка документов по ОТ"), "Разработка документов по ОТ")
        self.assertNotEqual(product_category("Разработка документов по ОТ"), "Не определено")

    def test_category_order_keeps_uncommon_product_instead_of_unknown_bucket(self):
        categories = sales_product_categories([
            {"products": [
                {"category": "Разработка документов по ОТ"},
                {"category": "СПК"},
                {"category": "Аттестации"},
                {"category": "Подтверждение аттестата"},
                {"category": "Системы менеджмента"},
            ]},
        ])
        self.assertEqual(categories, [
            "Системы менеджмента",
            "СПК",
            "Аттестации",
            "Подтверждение аттестата",
            "Разработка документов по ОТ",
        ])


if __name__ == "__main__":
    unittest.main()
