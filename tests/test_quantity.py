import unittest
from order_preview import quantities

class QuantityTests(unittest.TestCase):
    def test_written(self):
        for text,expected in [("周期为三秒","3秒"),("三 秒","3秒"),("二十毫秒","20毫秒"),
                ("十二秒","12秒"),("两秒","2秒"),("三点五秒","3.5秒"),("一百零五秒","105秒"),
                ("三十六位","36位"),("3 秒","3秒"),("3.0秒","3秒")]:
            with self.subTest(text=text):
                self.assertEqual(quantities(text),{expected})

    def test_distinct(self):
        for text in ("五秒","3毫秒","三毫秒","3ms","13秒","三十秒","0.3秒"):
            self.assertNotIn("3秒",quantities(text))
        self.assertNotEqual(quantities("2ms"),quantities("5ms"))

    def test_no_unit(self):
        self.assertFalse(quantities("三种模式，按一下，Type-C，第一批"))
