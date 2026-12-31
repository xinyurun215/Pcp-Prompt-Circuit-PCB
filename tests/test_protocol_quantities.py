import unittest

from pcp_requirements.quantities import quantities, values


class ProtocolQuantities(unittest.TestCase):
    def test_number_in_protocol_or_model_is_not_a_bit_count(self):
        for name in ("RS-485", "rs‑422", "EIA–232", "ISO-11898", "MAX-3485", "USB-2.0", "RS－485",
                     "RS485", "STM32F103"):
            with self.subTest(name=name):
                self.assertEqual(list(values(f"核对 {name} 位时序")), [])
                self.assertEqual(quantities(f"{name}位时序，数据宽度 8 位"), {"8位"})

    def test_real_bit_counts_still_require_evidence(self):
        for text in ("485位", "帧长 485 位", "位宽四百八十五位", "RS-485 位时序，每帧 485 位"):
            with self.subTest(text=text):
                self.assertEqual(quantities(text), {"485位"})
        self.assertEqual(quantities("RS-485 8～12 位"), {"8位", "12位"})

    def test_physical_quantities_and_signs_are_retained(self):
        text = "RS-485 位时序 2 μs，终端 120 Ω，输入 -5 V，误差 1.5%，温度 −10～55 °C"
        self.assertEqual(quantities(text), {"2μs", "120Ω", "-5V", "1.5%", "-10°C", "55°C"})
        self.assertEqual(quantities("485 mV，3V-5V，10ms-20ms"), {"485mV", "3V", "5V", "10ms", "20ms"})
