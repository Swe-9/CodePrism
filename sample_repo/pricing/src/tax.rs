//! Tax engine (Rust): VAT/GST rates and invoice rounding. Indexing fixture only.
use std::collections::HashMap;
use std::fmt;

#[derive(Debug)]
pub enum TaxError {
    UnknownCountry(String),
    NegativeAmount,
}

impl fmt::Display for TaxError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            TaxError::UnknownCountry(code) => write!(f, "no tax rate for {code}"),
            TaxError::NegativeAmount => write!(f, "amount must not be negative"),
        }
    }
}

pub struct TaxTable {
    rates_bp: HashMap<String, u32>,
}

impl TaxTable {
    /// Rates in basis points (2000 = 20%).
    pub fn standard() -> Self {
        let mut rates_bp = HashMap::new();
        rates_bp.insert("GB".to_string(), 2000);
        rates_bp.insert("DE".to_string(), 1900);
        rates_bp.insert("IN".to_string(), 1800);
        rates_bp.insert("US".to_string(), 0);
        TaxTable { rates_bp }
    }

    /// Tax in cents, rounded half-up; errors on unknown countries or negative amounts.
    pub fn tax_cents(&self, country: &str, amount_cents: i64) -> Result<i64, TaxError> {
        if amount_cents < 0 {
            return Err(TaxError::NegativeAmount);
        }
        let rate = self
            .rates_bp
            .get(country)
            .ok_or_else(|| TaxError::UnknownCountry(country.to_string()))?;
        Ok((amount_cents * *rate as i64 + 5_000) / 10_000)
    }
}
