import unittest
from decimal import Decimal

from pricing import PRICE_TABLE, Pricing, lookup_pricing, normalize_service_tier


class TestPricing(unittest.TestCase):
    def test_cost_charges_each_token_class_at_its_price(self):
        pricing = Pricing(
            input_per_million=Decimal("4.00"),
            output_per_million=Decimal("20.00"),
            cache_read_per_million=Decimal("0.20"),
            cache_write_per_million=Decimal("5.00"),
        )
        cost = pricing.cost_usd(
            input_tokens=1_000_000,
            output_tokens=100_000,
            cached_input_tokens=500_000,
            cache_write_input_tokens=200_000,
        )
        # 300k uncached * 4 + 500k * 0.2 + 200k * 5 + 100k * 20, per million
        self.assertEqual(cost, Decimal("1.2") + Decimal("0.1") + Decimal("1.0") + Decimal("2.0"))

    def test_uncached_input_is_never_negative(self):
        pricing = Pricing(input_per_million=Decimal("1"), output_per_million=Decimal("1"))
        cost = pricing.cost_usd(
            input_tokens=10, output_tokens=0, cached_input_tokens=8, cache_write_input_tokens=8
        )
        self.assertEqual(cost, Decimal(16) / Decimal(1_000_000))

    def test_cache_prices_default_to_input_price(self):
        pricing = Pricing(input_per_million=3, output_per_million=15)
        self.assertEqual(
            pricing.cost_usd(input_tokens=1_000_000, output_tokens=0, cached_input_tokens=1_000_000),
            Decimal("3"),
        )

    def test_negative_and_invalid_token_counts_count_as_zero(self):
        pricing = Pricing(input_per_million=1, output_per_million=1)
        self.assertEqual(pricing.cost_usd(input_tokens=-5, output_tokens="x"), Decimal(0))

    def test_worst_case_prices_all_input_at_highest_input_price(self):
        pricing = PRICE_TABLE["bedrock:global.moonshotai.kimi-k3.1:default"]
        worst = pricing.worst_case_usd(input_tokens=1_000_000, output_tokens=1_000_000)
        self.assertEqual(worst, Decimal("5.00") + Decimal("20.00"))
        self.assertGreaterEqual(
            worst,
            pricing.cost_usd(
                input_tokens=1_000_000,
                output_tokens=1_000_000,
                cache_write_input_tokens=1_000_000,
            ),
        )

    def test_rejects_negative_or_non_finite_prices(self):
        with self.assertRaises(ValueError):
            Pricing(input_per_million=-1, output_per_million=1)
        with self.assertRaises(ValueError):
            Pricing(input_per_million=Decimal("NaN"), output_per_million=1)
        with self.assertRaises(ValueError):
            Pricing(input_per_million=float("inf"), output_per_million=1)
        with self.assertRaises(ValueError):
            Pricing(input_per_million=True, output_per_million=1)

    def test_dict_round_trip(self):
        pricing = Pricing(input_per_million="1.5", output_per_million="6", cache_read_per_million="0.1")
        self.assertEqual(Pricing.from_dict(pricing.to_dict()), pricing)


class TestPriceTable(unittest.TestCase):
    def test_standard_kimi_prices_match_model_cards(self):
        expected = {
            "global.moonshotai.kimi-k3.1": ("4.00", "20.00", "0.20", "5.00"),
            "us.moonshotai.kimi-k3.1": ("4.40", "22.00", "0.22", "5.50"),
            "global.moonshotai.kimi-k3": ("3.00", "15.00", "0.30", "3.75"),
            "us.moonshotai.kimi-k3": ("3.30", "16.50", "0.33", "4.125"),
        }
        for model, (inp, out, read, write) in expected.items():
            with self.subTest(model=model):
                pricing = PRICE_TABLE[f"bedrock:{model}:default"]
                self.assertEqual(pricing.input_per_million, Decimal(inp))
                self.assertEqual(pricing.output_per_million, Decimal(out))
                self.assertEqual(pricing.cache_read_per_million, Decimal(read))
                self.assertEqual(pricing.cache_write_per_million, Decimal(write))

    def test_flex_and_priority_tiers_scale_standard_prices(self):
        standard = PRICE_TABLE["bedrock:us.moonshotai.kimi-k3:default"]
        flex = PRICE_TABLE["bedrock:us.moonshotai.kimi-k3:flex"]
        priority = PRICE_TABLE["bedrock:us.moonshotai.kimi-k3:priority"]
        self.assertEqual(flex.input_per_million, standard.input_per_million * Decimal("0.5"))
        self.assertEqual(flex.cache_write_per_million, Decimal("2.0625"))
        self.assertEqual(priority.output_per_million, Decimal("28.875"))
        self.assertEqual(priority.cache_write_per_million, Decimal("7.21875"))

    def test_lookup_by_provider_model_and_tier(self):
        self.assertIs(
            lookup_pricing("bedrock", "global.moonshotai.kimi-k3.1", "flex"),
            PRICE_TABLE["bedrock:global.moonshotai.kimi-k3.1:flex"],
        )
        self.assertIs(
            lookup_pricing("bedrock-converse", "global.moonshotai.kimi-k3.1", "priority"),
            PRICE_TABLE["bedrock:global.moonshotai.kimi-k3.1:priority"],
        )

    def test_lookup_defaults_to_standard_tier_and_accepts_bare_model_id(self):
        default = PRICE_TABLE["bedrock:global.moonshotai.kimi-k3.1:default"]
        self.assertIs(lookup_pricing("bedrock", "global.moonshotai.kimi-k3.1"), default)
        self.assertIs(lookup_pricing("", "global.moonshotai.kimi-k3.1"), default)
        self.assertIs(lookup_pricing("bedrock", "GLOBAL.moonshotai.kimi-k3.1", "standard"), default)
        self.assertIs(lookup_pricing("", "bedrock:global.moonshotai.kimi-k3.1:default"), default)

    def test_unknown_model_provider_or_tier_returns_none(self):
        self.assertIsNone(lookup_pricing("bedrock", "unknown-model"))
        self.assertIsNone(lookup_pricing("openrouter", "global.moonshotai.kimi-k3.1"))
        self.assertIsNone(lookup_pricing("bedrock", "global.moonshotai.kimi-k3.1", "reserved"))
        self.assertIsNone(lookup_pricing("bedrock", ""))
        self.assertIsNone(normalize_service_tier("bogus"))
        self.assertEqual(normalize_service_tier(None), "default")


if __name__ == "__main__":
    unittest.main()
