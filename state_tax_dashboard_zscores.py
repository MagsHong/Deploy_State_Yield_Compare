"""
State Tax-Adjusted Fixed Income Comparison Dashboard
Generates an interactive HTML dashboard comparing after-tax yields for:
- Corporate Bonds (Federal + State tax)
- Treasuries (Federal tax only - exempt from state tax)
- In-State Municipal Bonds (No tax for most states, except those with Muni_In_State_Exempt=FALSE)
- Out-of-State Municipal Bonds (State tax only - no federal tax)

Author: Maggie Hong
Bode last updated: Feb 17th, 2026
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
import json
import os

# ============================================================================
# CONFIGURATION
# ============================================================================

# Federal tax rates by period (top marginal rate for high earners)
FEDERAL_TAX_RATES = {
    (datetime(2003, 1, 1), datetime(2012, 12, 31)): 0.35,
    (datetime(2013, 1, 1), datetime(2017, 12, 31)): 0.434,
    (datetime(2018, 1, 1), datetime(2099, 12, 31)): 0.408,
}

# Path to state tax rates CSV
STATE_TAX_CSV_PATH = os.path.join(os.path.dirname(__file__), 'state_tax_rates.csv')

# Output HTML path
OUTPUT_HTML_PATH = os.path.join(os.path.dirname(__file__), 'state_tax_dashboard.html')

# ============================================================================
# DATA LOADING FUNCTIONS
# ============================================================================

def get_federal_tax_rate(date):
    """Get federal tax rate for a given date."""
    for (start, end), rate in FEDERAL_TAX_RATES.items():
        if start <= date <= end:
            return rate
    return 0.408  # Default to current rate

def load_state_tax_rates(csv_path=STATE_TAX_CSV_PATH):
    """Load state tax rates from CSV file."""
    df = pd.read_csv(csv_path)
    return df

def get_state_tax_rate(state_code, year, state_tax_df):
    """Get state tax rate for a given state and year."""
    year_col = str(year)
    if year_col not in state_tax_df.columns:
        # Use nearest available year
        available_years = [c for c in state_tax_df.columns if c.isdigit()]
        year_col = max([y for y in available_years if int(y) <= year], default=available_years[-1])

    state_row = state_tax_df[state_tax_df['State_Code'] == state_code]
    if state_row.empty:
        return 0.0
    return state_row[year_col].values[0] / 100  # Convert from percentage to decimal

def is_muni_in_state_exempt(state_code, state_tax_df):
    """Check if in-state munis are exempt from state tax."""
    state_row = state_tax_df[state_tax_df['State_Code'] == state_code]
    if state_row.empty:
        return True
    return state_row['Muni_In_State_Exempt'].values[0] == True or state_row['Muni_In_State_Exempt'].values[0] == 'TRUE'

def load_yield_data_from_bloomberg():
    """
    Load yield data from Bloomberg API.
    Replace this with actual Bloomberg connection code.
    """
    try:
        import blpapi

        # Bloomberg connection settings
        sessionOptions = blpapi.SessionOptions()
        sessionOptions.setServerHost("localhost")
        sessionOptions.setServerPort(8194)

        session = blpapi.Session(sessionOptions)
        if not session.start():
            raise Exception("Failed to start Bloomberg session")

        if not session.openService("//blp/refdata"):
            raise Exception("Failed to open Bloomberg service")

        refDataService = session.getService("//blp/refdata")

        # Request historical data
        end_date = datetime.now()
        start_date = end_date - timedelta(days=365 * 10 + 30)  # 10 years + buffer

        securities = {
            'corps_01y': 'I38110US Index',   # ICE BofA 0-1 Year US Corporate Index
            'corps_13y': 'LF99TRUU Index',   # ICE BofA 1-3 Year US Corporate Index
            'munis': 'BVGA2F01 BVLI Index',
            #'munis': 'BMSC1A01 BVLI Index',          # 1Y Municipal Bval Index
            'treasury': 'I01061US Index'  # Treasury Yield
        }

        fields = ['PX_LAST', 'INDEX_YIELD_TO_WORST', 'INDEX_OAS_TSY']

        all_data = {}

        for name, ticker in securities.items():
            request = refDataService.createRequest("HistoricalDataRequest")
            request.getElement("securities").appendValue(ticker)

            for field in fields:
                request.getElement("fields").appendValue(field)

            request.set("startDate", start_date.strftime("%Y%m%d"))
            request.set("endDate", end_date.strftime("%Y%m%d"))
            request.set("periodicitySelection", "DAILY")

            session.sendRequest(request)

            data = []
            while True:
                ev = session.nextEvent(500)
                for msg in ev:
                    if msg.hasElement("securityData"):
                        secData = msg.getElement("securityData")
                        fieldDataArray = secData.getElement("fieldData")
                        for i in range(fieldDataArray.numValues()):
                            fieldData = fieldDataArray.getValueAsElement(i)
                            date = fieldData.getElementAsDatetime("date")
                            row = {'date': pd.Timestamp(date.year, date.month, date.day)}
                            for field in fields:
                                if fieldData.hasElement(field):
                                    row[field] = fieldData.getElementAsFloat(field)
                            data.append(row)

                if ev.eventType() == blpapi.Event.RESPONSE:
                    break

            all_data[name] = pd.DataFrame(data)

        session.stop()

        # Merge data — average the 0-1Y and 1-3Y ICE corporate indices
        corps_01 = all_data['corps_01y'].rename(columns={
            'PX_LAST': 'corps_01y_yield', 'INDEX_YIELD_TO_WORST': 'corps_01y_ytw', 'INDEX_OAS_TSY': 'corps_01y_oas'
        })
        corps_13 = all_data['corps_13y'].rename(columns={
            'PX_LAST': 'corps_13y_yield', 'INDEX_YIELD_TO_WORST': 'corps_13y_ytw', 'INDEX_OAS_TSY': 'corps_13y_oas'
        })

        df = corps_01.merge(corps_13, on='date', how='outer')
        df = df.merge(all_data['munis'].rename(columns={'PX_LAST': 'muni_yield'}), on='date', how='outer')
        df = df.merge(all_data['treasury'].rename(columns={'INDEX_YIELD_TO_WORST': 'treasury_yield'}), on='date', how='outer')
        df = df.set_index('date').sort_index()

        # Use yield to worst if available, then average the two corporate indices
        c01 = df['corps_01y_ytw'].fillna(df['corps_01y_yield'])
        c13 = df['corps_13y_ytw'].fillna(df['corps_13y_yield'])
        df['corps_yield'] = pd.concat([c01, c13], axis=1).mean(axis=1)

        # Average OAS to Treasury for both corp indices (Bloomberg returns bps)
        oas_01 = df['corps_01y_oas'] if 'corps_01y_oas' in df.columns else pd.Series(index=df.index)
        oas_13 = df['corps_13y_oas'] if 'corps_13y_oas' in df.columns else pd.Series(index=df.index)
        df['corps_oas'] = pd.concat([oas_01, oas_13], axis=1).mean(axis=1)

        # Attach data source metadata
        df.attrs['index_names'] = {
            'corps': 'I38110US Index (0-1Y) & LF99TRUU Index (1-3Y) Avg',
            'treasury': 'I01061US Index',
            'muni': 'BVGA2F01 BVLI Index'
        }

        return df

    except Exception as e:
        print(f"Bloomberg connection failed: {e}")
        print("Using sample data for demonstration...")
        return None

def load_yield_data_from_csv():
    """Load yield data from CSV files if Bloomberg is not available."""
    base_path = os.path.dirname(__file__)

    # Try to load from existing CSV files
    try:
        # Check for C51C corporate yield file
        corp_path = os.path.join(base_path, 'C51C_Index.csv')
        if os.path.exists(corp_path):
            corps_df = pd.read_csv(corp_path, parse_dates=['Date'])
            corps_df = corps_df.rename(columns={'Date': 'date', 'YTW': 'corps_yield'})
        else:
            corps_df = None
    except:
        corps_df = None

    if corps_df is not None:
        corps_df.attrs['index_names'] = {
            'corps': 'C51C Index (CSV)',
            'treasury': 'CSV Data',
            'muni': 'CSV Data'
        }

    return corps_df

def generate_sample_data():
    """Generate sample yield data for demonstration when no data source is available."""
    print("Generating sample data for demonstration...")

    end_date = datetime.now()
    start_date = end_date - timedelta(days=365 * 10)

    dates = pd.date_range(start=start_date, end=end_date, freq='B')  # Business days

    np.random.seed(42)

    # Base yields with realistic trends
    n = len(dates)

    # Treasury yields: started low (~2%), rose to ~4-5%
    treasury_base = np.linspace(2.0, 4.5, n) + np.cumsum(np.random.randn(n) * 0.02)
    treasury_base = np.clip(treasury_base, 0.5, 5.5)

    # Corporate yields: average of 0-1Y and 1-3Y ICE Corp indices (spread over treasury)
    corp_spread = 1.5 + np.random.randn(n) * 0.1
    corps_base = treasury_base + corp_spread

    # Muni yields: typically lower than treasury due to tax exemption
    muni_ratio = 0.75 + np.random.randn(n) * 0.05
    muni_base = treasury_base * muni_ratio

    # OAS spread (typically 30-200bps for short-term corps, stored as % like Bloomberg)
    oas_spread = (80 + np.cumsum(np.random.randn(n) * 1)) / 100
    oas_spread = np.clip(oas_spread, 0.30, 2.00)

    df = pd.DataFrame({
        'date': dates,
        'corps_yield': corps_base,
        'muni_yield': muni_base,
        'treasury_yield': treasury_base,
        'corps_oas': oas_spread
    })

    df = df.set_index('date')

    # Attach data source metadata
    df.attrs['index_names'] = {
        'corps': 'Sample Data (0-1Y/1-3Y Corp Avg)',
        'treasury': 'Sample Data (Treasury)',
        'muni': 'Sample Data (Muni AA GO 1Y)'
    }

    return df

def load_yield_data():
    """Main function to load yield data from available sources."""
    # Try Bloomberg first
    df = load_yield_data_from_bloomberg()

    if df is None:
        # Try CSV files
        df = load_yield_data_from_csv()

    if df is None:
        # Generate sample data
        df = generate_sample_data()

    return df

# ============================================================================
# AFTER-TAX YIELD CALCULATIONS
# ============================================================================

def calculate_after_tax_yields(df, state_code, state_tax_df):
    """
    Calculate after-tax yields for all bond types based on selected state.

    Returns DataFrame with:
    - corps_after_tax: Corporate bonds (federal + state tax)
    - treasury_after_tax: Treasuries (federal tax only)
    - muni_in_state: In-state munis (no tax, except states where Muni_In_State_Exempt=FALSE)
    - muni_out_state: Out-of-state munis (state tax only)
    """
    result_df = df.copy()

    # Check if in-state munis are exempt (FALSE for IL, IA, WI, etc. per CSV)
    muni_in_state_exempt = is_muni_in_state_exempt(state_code, state_tax_df)

    for date in result_df.index:
        year = date.year

        # Get tax rates
        federal_rate = get_federal_tax_rate(date)
        state_rate = get_state_tax_rate(state_code, year, state_tax_df)

        # Corporate bonds: taxed at both federal AND state
        # Combined rate = federal + state * (1 - federal) for deductibility,
        # but for simplicity using additive since most high earners don't get full deduction
        combined_rate = federal_rate + state_rate
        combined_rate = min(combined_rate, 0.95)  # Cap at 95%

        corps_yield = result_df.loc[date, 'corps_yield'] if 'corps_yield' in result_df.columns else 0
        treasury_yield = result_df.loc[date, 'treasury_yield'] if 'treasury_yield' in result_df.columns else 0
        muni_yield = result_df.loc[date, 'muni_yield'] if 'muni_yield' in result_df.columns else 0

        # Corporate after-tax (federal + state)
        result_df.loc[date, 'corps_after_tax'] = corps_yield * (1 - combined_rate)

        # Treasury after-tax (federal only - exempt from state tax)
        result_df.loc[date, 'treasury_after_tax'] = treasury_yield * (1 - federal_rate)

        # In-state municipal (no tax for most states)
        if muni_in_state_exempt:
            result_df.loc[date, 'muni_in_state'] = muni_yield  # No tax
        else:
            # State taxes in-state munis at state rate (Muni_In_State_Exempt=FALSE)
            result_df.loc[date, 'muni_in_state'] = muni_yield * (1 - state_rate)

        # Out-of-state municipal (state tax only, no federal)
        result_df.loc[date, 'muni_out_state'] = muni_yield * (1 - state_rate)

    return result_df

def calculate_spreads(df):
    """Calculate yield spreads between different bond types."""
    df['spread_corp_vs_muni_in'] = df['corps_after_tax'] - df['muni_in_state']
    df['spread_corp_vs_muni_out'] = df['corps_after_tax'] - df['muni_out_state']
    df['spread_treasury_vs_muni_in'] = df['treasury_after_tax'] - df['muni_in_state']
    df['spread_treasury_vs_muni_out'] = df['treasury_after_tax'] - df['muni_out_state']
    df['spread_corp_vs_treasury'] = df['corps_after_tax'] - df['treasury_after_tax']

    return df

def calculate_percentiles(df, column):
    """Calculate rolling percentile for a column."""
    return df[column].rank(pct=True)

def export_verification_csv(yield_df, state_tax_df, state_code='CA'):
    """
    Export a CSV with after-tax yields, spreads, z-scores, and percentile ranks
    for easy verification in Excel. Includes 10Y and 5Y lookback statistics.
    """
    # Calculate after-tax yields for the selected state
    df = calculate_after_tax_yields(yield_df, state_code, state_tax_df)
    df = calculate_spreads(df)

    # Build output DataFrame
    out = pd.DataFrame(index=df.index)
    out.index.name = 'Date'

    # Pre-tax yields
    out['Corps_PreTax_Yield'] = df['corps_yield']
    out['Treasury_PreTax_Yield'] = df['treasury_yield']
    out['Muni_PreTax_Yield'] = df['muni_yield']

    # After-tax yields
    out['Corps_AfterTax_Yield'] = df['corps_after_tax']
    out['Treasury_AfterTax_Yield'] = df['treasury_after_tax']
    out['Muni_InState_AfterTax'] = df['muni_in_state']

    # Yield pickups (spreads)
    out['Spread_Corp_vs_Muni'] = df['spread_corp_vs_muni_in']
    out['Spread_Treasury_vs_Muni'] = df['spread_treasury_vs_muni_in']
    out['Spread_Corp_vs_Treasury'] = df['spread_corp_vs_treasury']

    # Z-scores and percentiles for both lookback windows
    for period_label, period_days in [('10Y', 365 * 10), ('5Y', 365 * 5)]:
        cutoff = out.index.max() - timedelta(days=period_days)
        mask = out.index >= cutoff
        subset = out.loc[mask]

        for spread_col, name in [
            ('Spread_Corp_vs_Muni', 'CorpVsMuni'),
            ('Spread_Treasury_vs_Muni', 'TrsyVsMuni')
        ]:
            series = subset[spread_col].dropna()
            mean_val = series.mean()
            std_val = series.std()

            # Expanding z-score within the lookback window
            zscore_col = f'ZScore_{name}_{period_label}'
            pct_col = f'Pctl_{name}_{period_label}'

            # Initialize with NaN
            out[zscore_col] = np.nan
            out[pct_col] = np.nan

            # Calculate expanding z-score and percentile within the window
            window_data = out.loc[mask, spread_col].dropna()
            expanding_mean = window_data.expanding(min_periods=2).mean()
            expanding_std = window_data.expanding(min_periods=2).std()
            zscores = (window_data - expanding_mean) / expanding_std.replace(0, np.nan)
            out.loc[zscores.index, zscore_col] = zscores

            # Expanding percentile rank within the window
            pct_ranks = window_data.expanding(min_periods=2).apply(
                lambda x: (x.values <= x.values[-1]).sum() / len(x) * 100, raw=False
            )
            out.loc[pct_ranks.index, pct_col] = pct_ranks

        # Also add period-level summary stats as columns for easy reference
        for spread_col, name in [
            ('Spread_Corp_vs_Muni', 'CorpVsMuni'),
            ('Spread_Treasury_vs_Muni', 'TrsyVsMuni')
        ]:
            series = subset[spread_col].dropna()
            out[f'Mean_{name}_{period_label}'] = np.where(mask, series.mean(), np.nan)
            out[f'StdDev_{name}_{period_label}'] = np.where(mask, series.std(), np.nan)

    # Tax rate info columns
    out['Federal_Tax_Rate'] = [get_federal_tax_rate(d) for d in out.index]
    out['State_Tax_Rate'] = [get_state_tax_rate(state_code, d.year, state_tax_df) for d in out.index]
    out['State'] = state_code

    # Round for readability
    float_cols = out.select_dtypes(include=[np.number]).columns
    out[float_cols] = out[float_cols].round(6)

    # Export
    output_path = os.path.join(os.path.dirname(__file__), f'verification_data_{state_code}.csv')
    out.to_csv(output_path)
    print(f"Verification CSV exported: {output_path}")
    print(f"   Rows: {len(out)}, Columns: {len(out.columns)}")
    return output_path

# ============================================================================
# HTML DASHBOARD GENERATION
# ============================================================================

def generate_html_dashboard(yield_df, state_tax_df, output_path=OUTPUT_HTML_PATH):
    """Generate the interactive HTML dashboard."""

    # --- Prepare state tax data for JS embedding ---
    year_cols = sorted([c for c in state_tax_df.columns if c.isdigit()])
    # States covered by the NO_TAX combined entry
    NO_TAX_CODES = {'TX', 'FL', 'WA', 'NV', 'SD', 'WY', 'AK', 'TN', 'NH'}

    state_tax_js = []
    for _, row in state_tax_df.iterrows():
        state_code = row['State_Code']
        # Skip individual no-tax states (covered by NO_TAX group button)
        if state_code in NO_TAX_CODES:
            continue

        current_rate = float(row[year_cols[-1]])
        if state_code == 'NO_TAX':
            category = 'no-tax'
        elif current_rate >= 8:
            category = 'high'
        else:
            category = 'other'

        entry = {
            'State': 'No State Tax' if state_code == 'NO_TAX' else row['State'],
            'State_Code': state_code,
            'Muni_In_State_Exempt': bool(
                row['Muni_In_State_Exempt'] == True
                or str(row['Muni_In_State_Exempt']).upper() == 'TRUE'
            ),
            'Category': category,
        }
        for y in year_cols:
            entry[y] = float(row[y])

        if state_code == 'NO_TAX':
            entry['Display'] = 'TX, FL, WA, NV, SD, WY, AK, TN, NH'

        state_tax_js.append(entry)

    # Sort: no-tax first, then high (rate desc), then other (rate desc)
    def sort_key(s):
        rate = s.get(year_cols[-1], 0)
        if s['Category'] == 'no-tax':
            return (0, 0)
        elif s['Category'] == 'high':
            return (1, -rate)
        else:
            return (2, -rate)
    state_tax_js.sort(key=sort_key)

    # --- Prepare yield data for JS embedding ---
    # Forward-fill NaN values then drop any remaining NaNs to avoid gaps
    cols_to_use = ['corps_yield', 'muni_yield', 'treasury_yield']
    has_oas = 'corps_oas' in yield_df.columns and yield_df['corps_oas'].notna().any()
    if has_oas:
        cols_to_use.append('corps_oas')
    yield_df_clean = yield_df[cols_to_use].ffill().dropna()
    
    yield_data_js = []
    for date_idx, row in yield_df_clean.iterrows():
        entry = {
            'date': date_idx.strftime('%Y-%m-%d'),
            'corps_yield': round(float(row['corps_yield']), 4),
            'muni_yield': round(float(row['muni_yield']), 4),
            'treasury_yield': round(float(row['treasury_yield']), 4)
        }
        if has_oas and pd.notna(row['corps_oas']):
            # Convert from % to bps (multiply by 100)
            entry['corps_oas'] = round(float(row['corps_oas']) * 100, 1)
        yield_data_js.append(entry)

    last_date = yield_df_clean.index.max()
    last_date_str = f"{last_date.strftime('%b')} {last_date.day}, {last_date.year}"

    # Get index names from data source metadata
    index_names = yield_df.attrs.get('index_names', {
        'corps': 'Corporate Index',
        'treasury': 'Treasury Index',
        'muni': 'Muni Index'
    })
    index_names_json = json.dumps(index_names)

    state_tax_json = json.dumps(state_tax_js)
    yield_data_json = json.dumps(yield_data_js)

    # --- HTML template (design matches copy, plus new features) ---
    html_template = '''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Short Term Deployment Accounts: State by State Comparison</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-date-fns"></script>
    <style>
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }

        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: #f8f9fa;
            min-height: 100vh;
            color: #2c3e50;
            padding: 20px 30px;
        }

        .dashboard-header {
            text-align: center;
            margin-bottom: 24px;
            padding-bottom: 20px;
            border-bottom: 2px solid #e8ecef;
        }

        .dashboard-header h1 {
            font-size: 1.5em;
            color: #2c3e50;
            font-weight: 700;
            margin-bottom: 10px;
            letter-spacing: -0.3px;
        }

        .dashboard-header .meta-info {
            display: flex;
            justify-content: center;
            gap: 30px;
            flex-wrap: wrap;
            color: #6c7a89;
            font-size: 0.85em;
        }

        .dashboard-header .meta-info span {
            display: inline-flex;
            align-items: center;
            gap: 5px;
        }

        .dashboard-header .meta-info strong {
            color: #2c3e50;
            font-weight: 600;
        }

        /* Controls Section */
        .controls-section {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 20px;
            margin-bottom: 24px;
        }

        .state-selector {
            background: #fff;
            padding: 18px 20px;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
        }

        .state-selector > label {
            display: block;
            font-weight: 600;
            color: #2c3e50;
            margin-bottom: 10px;
            font-size: 0.85em;
        }

        .state-categories {
            display: flex;
            flex-direction: column;
            gap: 8px;
        }

        .state-category {
            display: flex;
            align-items: center;
            gap: 8px;
            flex-wrap: wrap;
        }

        .state-category-label {
            font-size: 0.72em;
            color: #5a6c7d;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            font-weight: 500;
            min-width: 65px;
            display: flex;
            align-items: center;
            gap: 5px;
            flex-shrink: 0;
        }

        .state-pills {
            display: flex;
            flex-wrap: wrap;
            gap: 5px;
        }
       
        
        .state-btn {
            padding: 5px 10px;
            border: 1px solid #dce1e6;
            background: #fff;
            border-radius: 6px;
            cursor: pointer;
            font-size: 0.75em;
            color: #555;
            transition: all 0.15s ease;
            white-space: nowrap;
            min-width: 36px;
            text-align: center;
        }

        .state-btn:hover {
            border-color: #3498db;
            color: #3498db;
            background: #f0f7ff;
        }

        .state-btn.active {
            background: #3498db;
            color: #fff;
            border-color: #3498db;
            font-weight: 600;
        }

        /* Tax Info Panel */
        .tax-info-panel {
            background: #fff;
            padding: 18px 20px;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
        }

        .tax-info-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 15px;
        }

        .tax-info-header h3 {
            font-size: 0.9em;
            font-weight: 600;
            color: #2c3e50;
        }

        .toggle-btn {
            padding: 6px 12px;
            border: 1px solid #bdc3c7;
            background: #fff;
            border-radius: 5px;
            cursor: pointer;
            font-size: 0.8em;
            color: #7f8c8d;
            transition: all 0.15s ease;
        }

        .toggle-btn:hover {
            border-color: #3498db;
            color: #3498db;
        }

        .toggle-btn.active {
            background: #3498db;
            color: #fff;
            border-color: #3498db;
        }

        .tax-summary-row {
            display: flex;
            justify-content: space-between;
            padding: 10px 0;
            border-bottom: 1px solid #f0f0f0;
            font-size: 0.85em;
        }

        .tax-summary-row:last-child {
            border-bottom: none;
        }

        .tax-summary-row .label {
            color: #7f8c8d;
        }

        .tax-summary-row .value {
            font-weight: 600;
            color: #2c3e50;
        }

        .tax-history {
            margin-top: 15px;
            padding-top: 15px;
            border-top: 1px solid #ecf0f1;
            display: none;
        }

        .tax-history.visible {
            display: block;
        }

        .tax-history-title {
            font-size: 0.8em;
            color: #7f8c8d;
            margin-bottom: 10px;
        }

        .tax-history-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 6px;
        }

        .tax-year-item {
            background: #f8f9fa;
            padding: 6px 10px;
            border-radius: 4px;
            font-size: 0.75em;
            text-align: center;
        }

        .tax-year-item .year {
            color: #7f8c8d;
        }

        .tax-year-item .rate {
            font-weight: 600;
            color: #2c3e50;
        }

        /* Mini Chart in Tax Panel */
        .mini-chart-wrapper {
            margin-top: 20px;
            padding-top: 15px;
            border-top: 1px solid #ecf0f1;
        }

        .mini-chart-title {
            font-size: 0.8em;
            color: #7f8c8d;
            margin-bottom: 10px;
            text-align: center;
        }

        .mini-chart-canvas {
            width: 100% !important;
            height: 120px !important;
        }

        .mini-chart-header {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            margin-bottom: 8px;
        }

        .mini-chart-title {
            font-size: 0.8em;
            color: #7f8c8d;
            text-align: left;
            flex: 1;
        }

        .mini-period-select {
            padding: 3px 8px;
            font-size: 0.7em;
            border: 1px solid #dce1e6;
            border-radius: 4px;
            background: #fff;
            color: #555;
            cursor: pointer;
        }

        .mini-chart-values {
            display: flex;
            justify-content: space-around;
            margin-top: 8px;
            padding-top: 8px;
            border-top: 1px solid #f0f0f0;
        }

        .mini-value-item {
            text-align: center;
            font-size: 0.75em;
        }

        .mini-value-label {
            color: #95a5a6;
            display: block;
            margin-bottom: 2px;
        }

        .mini-value-number {
            font-weight: 700;
            color: #2c3e50;
        }
        }

        /* Time Period Bar */
        .time-period-bar {
            display: flex;
            align-items: center;
            gap: 12px;
            margin-bottom: 20px;
            padding: 10px 20px;
            background: #fff;
            border-radius: 10px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
        }

        .time-period-bar label {
            font-size: 0.8em;
            color: #7f8c8d;
            font-weight: 500;
            white-space: nowrap;
        }

        .period-pills {
            display: flex;
            gap: 5px;
        }

        .period-btn {
            padding: 5px 12px;
            border: 1px solid #dce1e6;
            background: #fff;
            border-radius: 6px;
            cursor: pointer;
            font-size: 0.75em;
            color: #7f8c8d;
            transition: all 0.15s ease;
            font-weight: 500;
        }

        .period-btn:hover {
            border-color: #3498db;
            color: #3498db;
        }

        .period-btn.active {
            background: #3498db;
            color: #fff;
            border-color: #3498db;
        }

        /* Charts Section */
        .charts-container {
            display: flex;
            flex-direction: column;
            gap: 25px;
        }

        .chart-section {
            background: #fff;
            border-radius: 12px;
            padding: 25px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
        }

        .chart-section-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 20px;
        }

        .chart-section-header h2 {
            font-size: 1em;
            font-weight: 600;
            color: #2c3e50;
        }

        .chart-index-subtitle {
            font-size: 0.72em;
            color: #95a5a6;
            margin-top: 4px;
            line-height: 1.5;
        }

        .chart-index-subtitle span {
            margin-right: 14px;
            white-space: nowrap;
        }

        .chart-controls {
            display: flex;
            gap: 10px;
        }

        .chart-row {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 25px;
        }

        .chart-wrapper {
            position: relative;
        }

        .chart-wrapper.full-width {
            grid-column: 1 / -1;
        }

        .chart-wrapper h3 {
            font-size: 0.85em;
            color: #7f8c8d;
            font-weight: 500;
            margin-bottom: 15px;
            text-align: center;
        }

        .chart-canvas {
            width: 100% !important;
            height: 320px !important;
        }

        .chart-canvas-small {
            width: 100% !important;
            height: 220px !important;
        }

        .stat-summary {
            display: flex;
            justify-content: center;
            gap: 20px;
            margin-top: 8px;
            padding-top: 8px;
            border-top: 1px solid #f0f0f0;
            flex-wrap: wrap;
        }

        .stat-item {
            text-align: center;
            font-size: 0.78em;
        }

        .stat-item .stat-label {
            color: #95a5a6;
            display: block;
            margin-bottom: 2px;
        }

        .stat-item .stat-value {
            font-weight: 700;
            color: #2c3e50;
        }

        .stat-item .stat-value.positive { color: #27ae60; }
        .stat-item .stat-value.negative { color: #c0392b; }

        .zscore-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 25px;
        }

        /* Current Values */
        .chart-current-values {
            display: flex;
            justify-content: center;
            gap: 24px;
            margin-top: 12px;
            padding-top: 10px;
            border-top: 1px solid #f0f0f0;
            flex-wrap: wrap;
        }

        .current-value-item {
            font-size: 0.8em;
            display: flex;
            align-items: center;
            gap: 6px;
        }

        .current-value-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            display: inline-block;
        }

        .current-value-label {
            color: #7f8c8d;
        }

        .current-value-number {
            font-weight: 700;
            color: #2c3e50;
        }

        /* Recommendations */
        .recommendations {
            background: #fff;
            border-radius: 12px;
            padding: 25px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
            margin-top: 25px;
        }

        .recommendations h3 {
            font-size: 1em;
            font-weight: 600;
            color: #2c3e50;
            margin-bottom: 15px;
        }

        .recommendations ul {
            list-style: none;
        }

        .recommendations li {
            padding: 12px 15px;
            margin-bottom: 8px;
            background: #f8f9fa;
            border-radius: 8px;
            font-size: 0.9em;
            line-height: 1.5;
            border-left: 3px solid #3498db;
        }

        .recommendations li.positive {
            border-left-color: #3498db;
        }

        .recommendations li.negative {
            border-left-color: #3498db;
        }

        .recommendations li.warning {
            border-left-color: #95a5a6;
        }

        /* Muni Tax Note (states that tax in-state munis) */
        .muni-tax-note {
            background: #fef9e7;
            border: 1px solid #f9e79f;
            border-radius: 8px;
            padding: 12px 15px;
            margin-top: 10px;
            font-size: 0.85em;
            color: #7d6608;
        }

        @media (max-width: 1200px) {
            .chart-row {
                grid-template-columns: 1fr;
            }
        }

        @media (max-width: 900px) {
            .controls-section {
                grid-template-columns: 1fr;
            }

            .dashboard-header .meta-info {
                flex-direction: column;
                gap: 6px;
            }
        }
    </style>
</head>
<body>
    <div class="dashboard-header">
        <h1>Short Term Deployment Accounts: State by State Comparison</h1>
        <div class="meta-info">
            <span><strong>Presented to:</strong> Brian Meaney</span>
            <span><strong>By:</strong> Maggie Hong</span>
            <span><strong>Date of last data update:</strong> <span id="lastDataUpdate">PLACEHOLDER_LAST_DATE</span></span>
        </div>
    </div>

    <div class="controls-section">
        <div class="state-selector">
            <label>Select State of Residency</label>
            <div class="state-categories">
                <div class="state-category">
                    <div class="state-category-label">No Tax</div>
                    <div class="state-pills" id="noTaxStates"></div>
                </div>
                <div class="state-category">
                    <div class="state-category-label">High Tax (8%+)</div>
                    <div class="state-pills" id="highTaxStates"></div>
                </div>
                <div class="state-category">
                    <div class="state-category-label">Other States</div>
                    <div class="state-pills" id="otherStates"></div>
                </div>
            </div>
        </div>

        <div class="tax-info-panel">
            <div class="tax-info-header">
                <h3>Tax Treatment: <span id="selectedStateName">-</span></h3>
                <button class="toggle-btn" id="historyToggle" onclick="toggleTaxHistory()">Show History</button>
            </div>

            <div class="tax-summary-row">
                <span class="label">Federal Rate</span>
                <span class="value" id="federalRate">40.8%</span>
            </div>
            <div class="tax-summary-row">
                <span class="label">State Rate</span>
                <span class="value" id="stateRate">-</span>
            </div>
            <div class="tax-summary-row">
                <span class="label">Total Tax Rate</span>
                <span class="value" id="totalTax">-</span>
            </div>
            <div class="tax-summary-row">
                <span class="label">Whether in state munis are taxed?</span>
                <span class="value" id="muniInTax">-</span>
            </div>

            <div class="tax-history" id="taxHistory">
                <div class="tax-history-title">State Tax Rate History (2020-2025)</div>
                <div class="tax-history-grid" id="taxHistoryGrid"></div>
            </div>

            <div class="muni-tax-note" id="muniTaxNote" style="display: none;"></div>

            <div class="mini-chart-wrapper">
                <div class="mini-chart-header">
                    <div class="mini-chart-title">Deployment Corporate Spread (OAS to Treasury)<br><span style="font-size: 0.85em; color: #95a5a6;">Avg of 0-1Y & 1-3Y Corp Indices</span></div>
                    <select class="mini-period-select" id="miniPeriodSelect" onchange="selectMiniPeriod(this.value)">
                        <option value="1M">1M</option>
                        <option value="3M">3M</option>
                        <option value="6M">6M</option>
                        <option value="1Y">1Y</option>
                        <option value="3Y">3Y</option>
                        <option value="5Y">5Y</option>
                        <option value="10Y" selected>10Y</option>
                    </select>
                </div>
                <canvas id="chartMiniSpread" class="mini-chart-canvas"></canvas>
                <div class="mini-chart-values">
                    <div class="mini-value-item">
                        <span class="mini-value-label">Current</span>
                        <span class="mini-value-number" id="miniCurrentValue">-</span>
                    </div>
                    <div class="mini-value-item">
                        <span class="mini-value-label">Avg</span>
                        <span class="mini-value-number" id="miniAvgValue">-</span>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <div class="time-period-bar">
        <label>Time Period:</label>
        <div class="period-pills">
            <button class="period-btn" data-period="1M" onclick="selectPeriod('1M')">1M</button>
            <button class="period-btn" data-period="3M" onclick="selectPeriod('3M')">3M</button>
            <button class="period-btn" data-period="6M" onclick="selectPeriod('6M')">6M</button>
            <button class="period-btn" data-period="1Y" onclick="selectPeriod('1Y')">1Y</button>
            <button class="period-btn" data-period="3Y" onclick="selectPeriod('3Y')">3Y</button>
            <button class="period-btn" data-period="5Y" onclick="selectPeriod('5Y')">5Y</button>
            <button class="period-btn active" data-period="10Y" onclick="selectPeriod('10Y')">10Y</button>
        </div>
    </div>

    <div class="charts-container">
        <div class="chart-section">
            <div class="chart-section-header">
                <div>
                    <h2>After-Tax Yield Comparison</h2>
                    <div class="chart-index-subtitle" id="subtitleAfterTax"></div>
                </div>
                <div class="chart-controls">
                    <button class="toggle-btn" id="outStateToggle" onclick="toggleOutState()">+ After-Tax Muni</button>
                </div>
            </div>
            <div class="chart-wrapper full-width">
                <canvas id="chartYieldComparison" class="chart-canvas"></canvas>
                <div class="chart-current-values" id="afterTaxValues"></div>
            </div>
        </div>

        <div class="chart-section">
            <div class="chart-section-header">
                <div>
                    <h2>Pre-Tax Yield Comparison</h2>
                    <div class="chart-index-subtitle" id="subtitlePreTax"></div>
                </div>
            </div>
            <div class="chart-wrapper full-width">
                <canvas id="chartPreTax" class="chart-canvas"></canvas>
                <div class="chart-current-values" id="preTaxValues"></div>
            </div>
        </div>

        <div class="chart-section">
            <div class="chart-section-header">
                <div>
                    <h2>Yield Pickup Analysis (After-Tax)</h2>
                    <div class="chart-index-subtitle" id="subtitlePickup"></div>
                </div>
            </div>
            <div class="chart-row">
                <div class="chart-wrapper">
                    <h3>Corporate vs Muni Spread</h3>
                    <canvas id="chartSpreadCorpMuni" class="chart-canvas"></canvas>
                    <div class="chart-current-values" id="spreadCorpMuniValues"></div>
                </div>
                <div class="chart-wrapper">
                    <h3>Treasury vs Muni Spread</h3>
                    <canvas id="chartSpreadTreasuryMuni" class="chart-canvas"></canvas>
                    <div class="chart-current-values" id="spreadTreasuryMuniValues"></div>
                </div>
            </div>
        </div>

        <div class="chart-section">
            <div class="chart-section-header">
                <div>
                    <h2>Z-Score &amp; Percentile Analysis (After-Tax Spreads)</h2>
                    <div class="chart-index-subtitle">
                        <span>Lookback window matches selected time period</span>
                        <span id="covidLabelSpreads" style="display:none; color:#e74c3c; font-weight:500;">COVID period excluded</span>
                    </div>
                </div>
                <button class="toggle-btn" id="covidToggleSpreads" onclick="toggleCovidExclusion()">Exclude COVID</button>
            </div>
            <div class="zscore-grid">
                <div class="chart-wrapper">
                    <h3>Corp vs Muni: Z-Score</h3>
                    <canvas id="chartZscoreCorpMuni" class="chart-canvas-small"></canvas>
                    <div class="stat-summary" id="zscoreCorpMuniStats"></div>
                </div>
                <div class="chart-wrapper">
                    <h3>Treasury vs Muni: Z-Score</h3>
                    <canvas id="chartZscoreTreasuryMuni" class="chart-canvas-small"></canvas>
                    <div class="stat-summary" id="zscoreTreasuryMuniStats"></div>
                </div>
                <div class="chart-wrapper">
                    <h3>Corp vs Muni: Percentile Rank</h3>
                    <canvas id="chartPctCorpMuni" class="chart-canvas-small"></canvas>
                    <div class="stat-summary" id="pctCorpMuniStats"></div>
                </div>
                <div class="chart-wrapper">
                    <h3>Treasury vs Muni: Percentile Rank</h3>
                    <canvas id="chartPctTreasuryMuni" class="chart-canvas-small"></canvas>
                    <div class="stat-summary" id="pctTreasuryMuniStats"></div>
                </div>
            </div>
        </div>

        <div class="chart-section">
            <div class="chart-section-header">
                <div>
                    <h2>Corp After-Tax / Muni Yield Ratio</h2>
                    <div class="chart-index-subtitle">
                        <span>Ratio &gt; 1.0 = Corps cheaper on after-tax basis</span>
                        <span>Ratio &lt; 1.0 = Munis cheaper</span>
                    </div>
                </div>
            </div>
            <div class="chart-wrapper full-width">
                <canvas id="chartCorpMuniRatio" class="chart-canvas"></canvas>
                <div class="chart-current-values" id="ratioValues"></div>
            </div>
        </div>

        <div class="chart-section">
            <div class="chart-section-header">
                <div>
                    <h2>Corp/Muni Ratio: Z-Score &amp; Percentile</h2>
                    <div class="chart-index-subtitle">
                        <span>Lookback window matches selected time period</span>
                        <span id="covidLabelRatio" style="display:none; color:#e74c3c; font-weight:500;">COVID period excluded</span>
                    </div>
                </div>
                <button class="toggle-btn" id="covidToggleRatio" onclick="toggleCovidExclusion()">Exclude COVID</button>
            </div>
            <div class="zscore-grid">
                <div class="chart-wrapper">
                    <h3>Corp/Muni Ratio: Z-Score</h3>
                    <canvas id="chartZscoreRatio" class="chart-canvas-small"></canvas>
                    <div class="stat-summary" id="zscoreRatioStats"></div>
                </div>
                <div class="chart-wrapper">
                    <h3>Corp/Muni Ratio: Percentile Rank</h3>
                    <canvas id="chartPctRatio" class="chart-canvas-small"></canvas>
                    <div class="stat-summary" id="pctRatioStats"></div>
                </div>
            </div>
        </div>
    </div>

    <script>
        // ====================================================================
        // DATA (embedded from Python)
        // ====================================================================
        const STATE_TAX_DATA = PLACEHOLDER_STATE_TAX_DATA;
        const EMBEDDED_YIELD_DATA = PLACEHOLDER_YIELD_DATA;
        const INDEX_NAMES = PLACEHOLDER_INDEX_NAMES;

        const FEDERAL_TAX_RATES = [
            { startYear: 2003, endYear: 2012, rate: 0.35 },
            { startYear: 2013, endYear: 2017, rate: 0.434 },
            { startYear: 2018, endYear: 2099, rate: 0.408 }
        ];

        // ====================================================================
        // GLOBALS
        // ====================================================================
        let yieldData = [];
        let charts = {};
        let selectedState = 'CA';
        let selectedPeriod = '10Y';
        let miniChartPeriod = '10Y';
        let showOutState = false;
        let showTaxHistory = false;
        let excludeCovid = false;

        // COVID period: Feb 15, 2020 – Jun 30, 2020
        const COVID_START = '2020-02-15';
        const COVID_END = '2020-06-30';

        const colors = {
            // After-tax (strong/vibrant colors)
            corps: '#2E59A8',
            treasury: '#27ae60',
            muniIn: '#e67e22',
            muniOut: '#c0392b',
            // Pre-tax (muted colors)
            corpsMuted: '#a3b5d8',
            treasuryMuted: '#a8d5ba',
            muniMuted: '#c9c9c9',
            // Other
            mean: '#F4A460',
            ratio: '#8E44AD',
            ratioFill: 'rgba(142, 68, 173, 0.12)',
            spreadFill: 'rgba(46, 89, 168, 0.15)',
            spreadFillAlt: 'rgba(46, 89, 168, 0.15)'
        };

        // ====================================================================
        // UTILITY FUNCTIONS
        // ====================================================================
        function getFederalTaxRate(year) {
            for (const period of FEDERAL_TAX_RATES) {
                if (year >= period.startYear && year <= period.endYear) {
                    return period.rate;
                }
            }
            return 0.408;
        }

        function getStateTaxRate(stateCode, year) {
            const stateData = STATE_TAX_DATA.find(s => s.State_Code === stateCode);
            if (!stateData) return 0;
            const yearKey = String(Math.min(Math.max(year, 2015), 2025));
            return (stateData[yearKey] || 0) / 100;
        }

        function isMuniInStateExempt(stateCode) {
            const stateData = STATE_TAX_DATA.find(s => s.State_Code === stateCode);
            return stateData ? stateData.Muni_In_State_Exempt : true;
        }

        function calculateAfterTaxYields(data, stateCode) {
            const muniExempt = isMuniInStateExempt(stateCode);
            return data.map(row => {
                const year = new Date(row.date).getFullYear();
                const federalRate = getFederalTaxRate(year);
                const stateRate = getStateTaxRate(stateCode, year);
                const combinedRate = Math.min(federalRate + stateRate, 0.95);

                const corpsAfterTax = row.corps_yield * (1 - combinedRate);
                const treasuryAfterTax = row.treasury_yield * (1 - federalRate);
                const muniInState = muniExempt ? row.muni_yield : row.muni_yield * (1 - stateRate);
                const muniOutState = row.muni_yield * (1 - stateRate);

                const corpMuniRatio = muniInState > 0 ? corpsAfterTax / muniInState : null;

                return {
                    ...row,
                    corps_after_tax: corpsAfterTax,
                    treasury_after_tax: treasuryAfterTax,
                    muni_in_state: muniInState,
                    muni_out_state: muniOutState,
                    spread_corp_muni: corpsAfterTax - muniInState,
                    corp_muni_ratio: corpMuniRatio
                };
            });
        }

        function getFilteredData(data) {
            if (selectedPeriod === '10Y') return data;
            const now = new Date();
            let start = new Date();
            switch (selectedPeriod) {
                case '1M': start.setMonth(now.getMonth() - 1); break;
                case '3M': start.setMonth(now.getMonth() - 3); break;
                case '6M': start.setMonth(now.getMonth() - 6); break;
                case '1Y': start.setFullYear(now.getFullYear() - 1); break;
                case '3Y': start.setFullYear(now.getFullYear() - 3); break;
                case '5Y': start.setFullYear(now.getFullYear() - 5); break;
            }
            const startStr = start.toISOString().split('T')[0];
            return data.filter(d => d.date >= startStr);
        }

        // ====================================================================
        // UI FUNCTIONS
        // ====================================================================
        function populateStateButtons() {
            const noTax = document.getElementById('noTaxStates');
            const highTax = document.getElementById('highTaxStates');
            const other = document.getElementById('otherStates');

            STATE_TAX_DATA.forEach(state => {
                const btn = document.createElement('button');
                btn.className = 'state-btn';
                btn.textContent = state.Display || state.State;
                btn.dataset.code = state.State_Code;
                btn.onclick = () => selectState(state.State_Code);

                if (state.Category === 'no-tax') {
                    noTax.appendChild(btn);
                } else if (state.Category === 'high') {
                    highTax.appendChild(btn);
                } else {
                    other.appendChild(btn);
                }
            });
        }

        function selectState(stateCode) {
            selectedState = stateCode;
            document.querySelectorAll('.state-btn').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.code === stateCode);
            });
            updateDashboard();
        }

        function selectPeriod(period) {
            selectedPeriod = period;
            document.querySelectorAll('.period-btn').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.period === period);
            });
            updateCharts();
        }

        function toggleOutState() {
            showOutState = !showOutState;
            document.getElementById('outStateToggle').classList.toggle('active', showOutState);
            document.getElementById('outStateToggle').textContent = showOutState ? '- After-Tax Muni' : '+ After-Tax Muni';
            updateCharts();
        }

        function toggleTaxHistory() {
            showTaxHistory = !showTaxHistory;
            document.getElementById('taxHistory').classList.toggle('visible', showTaxHistory);
            document.getElementById('historyToggle').classList.toggle('active', showTaxHistory);
            document.getElementById('historyToggle').textContent = showTaxHistory ? 'Hide History' : 'Show History';
        }

        function updateTaxInfo() {
            const stateData = STATE_TAX_DATA.find(s => s.State_Code === selectedState);
            if (!stateData) return;

            const currentYear = new Date().getFullYear();
            const federalRate = getFederalTaxRate(currentYear) * 100;
            const stateRate = stateData['2025'] || 0;
            const totalTax = Math.min(federalRate + stateRate, 95);

            document.getElementById('selectedStateName').textContent = stateData.State;
            document.getElementById('federalRate').textContent = federalRate.toFixed(1) + '%';
            document.getElementById('stateRate').textContent = stateRate.toFixed(1) + '%';
            document.getElementById('totalTax').textContent = totalTax.toFixed(1) + '%';
            document.getElementById('muniInTax').textContent = stateData.Muni_In_State_Exempt ? 'Tax-Free' : stateRate.toFixed(1) + '% (' + stateData.State_Code + ')';

            const muniTaxNote = document.getElementById('muniTaxNote');
            if (!stateData.Muni_In_State_Exempt) {
                muniTaxNote.style.display = 'block';
                muniTaxNote.innerHTML = '<strong>' + stateData.State + ' Exception:</strong> ' + stateData.State_Code + ' taxes all municipal bond interest regardless of issuer state.';
            } else {
                muniTaxNote.style.display = 'none';
            }

            const historyGrid = document.getElementById('taxHistoryGrid');
            historyGrid.innerHTML = '';
            for (let year = 2020; year <= 2025; year++) {
                const rate = stateData[String(year)] || 0;
                const item = document.createElement('div');
                item.className = 'tax-year-item';
                item.innerHTML = '<div class="year">' + year + '</div><div class="rate">' + rate.toFixed(1) + '%</div>';
                historyGrid.appendChild(item);
            }
        }

        function renderCurrentValues(containerId, items) {
            const container = document.getElementById(containerId);
            if (!container) return;
            container.innerHTML = items.map(item =>
                '<span class="current-value-item">' +
                    '<span class="current-value-dot" style="background:' + item.color + '"></span>' +
                    '<span class="current-value-label">' + item.label + ':</span>' +
                    '<span class="current-value-number">' + item.value + '</span>' +
                '</span>'
            ).join('');
        }

        // ====================================================================
        // CHARTS
        // ====================================================================
        function initCharts() {
            const commonOptions = {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { intersect: false, mode: 'index' },
                plugins: {
                    legend: {
                        display: true,
                        position: 'top',
                        labels: { color: '#7f8c8d', usePointStyle: true, padding: 15, font: { size: 11 } }
                    },
                    tooltip: {
                        backgroundColor: '#fff',
                        titleColor: '#2c3e50',
                        bodyColor: '#555',
                        borderColor: '#e0e0e0',
                        borderWidth: 1,
                        callbacks: {
                            label: function(ctx) { return ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(2) + '%'; }
                        }
                    }
                },
                scales: {
                    x: {
                        type: 'time',
                        time: { unit: 'quarter', displayFormats: { quarter: 'MMM yyyy' } },
                        grid: { color: '#f0f0f0' },
                        ticks: { color: '#95a5a6', maxTicksLimit: 10 }
                    },
                    y: {
                        grid: { color: '#f0f0f0' },
                        ticks: { color: '#95a5a6', callback: function(v) { return v.toFixed(1) + '%'; } }
                    }
                }
            };

            charts.yieldComparison = new Chart(document.getElementById('chartYieldComparison').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(commonOptions))
            });

            charts.preTax = new Chart(document.getElementById('chartPreTax').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(commonOptions))
            });

            charts.spreadCorpMuni = new Chart(document.getElementById('chartSpreadCorpMuni').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(commonOptions))
            });

            charts.spreadTreasuryMuni = new Chart(document.getElementById('chartSpreadTreasuryMuni').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(commonOptions))
            });

            // Z-Score and Percentile charts
            const zscoreOptions = {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { intersect: false, mode: 'index' },
                plugins: {
                    legend: { display: true, position: 'top', labels: { color: '#7f8c8d', usePointStyle: true, padding: 12, font: { size: 10 } } },
                    tooltip: {
                        backgroundColor: '#fff', titleColor: '#2c3e50', bodyColor: '#555',
                        borderColor: '#e0e0e0', borderWidth: 1,
                        callbacks: { label: function(ctx) { return ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(2); } }
                    }
                },
                scales: {
                    x: { type: 'time', time: { unit: 'quarter', displayFormats: { quarter: 'MMM yyyy' } }, grid: { color: '#f0f0f0' }, ticks: { color: '#95a5a6', maxTicksLimit: 8 } },
                    y: { grid: { color: '#f0f0f0' }, ticks: { color: '#95a5a6', callback: function(v) { return v.toFixed(1); } } }
                }
            };

            const pctOptions = JSON.parse(JSON.stringify(zscoreOptions));
            pctOptions.scales.y.min = 0;
            pctOptions.scales.y.max = 100;
            pctOptions.scales.y.ticks = { color: '#95a5a6', callback: function(v) { return v + '%'; } };
            pctOptions.plugins.tooltip.callbacks = { label: function(ctx) { return ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(1) + '%'; } };

            charts.zscoreCorpMuni = new Chart(document.getElementById('chartZscoreCorpMuni').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(zscoreOptions))
            });
            charts.pctCorpMuni = new Chart(document.getElementById('chartPctCorpMuni').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(pctOptions))
            });
            charts.zscoreTreasuryMuni = new Chart(document.getElementById('chartZscoreTreasuryMuni').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(zscoreOptions))
            });
            charts.pctTreasuryMuni = new Chart(document.getElementById('chartPctTreasuryMuni').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(pctOptions))
            });

            // Corp/Muni ratio chart (y-axis is ratio, not %)
            const ratioOptions = JSON.parse(JSON.stringify(commonOptions));
            ratioOptions.scales.y.ticks = { color: '#95a5a6', callback: function(v) { return v.toFixed(2) + 'x'; } };
            ratioOptions.plugins.tooltip.callbacks = { label: function(ctx) { return ctx.dataset.label + ': ' + ctx.parsed.y.toFixed(3) + 'x'; } };
            charts.corpMuniRatio = new Chart(document.getElementById('chartCorpMuniRatio').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: ratioOptions
            });

            // Ratio Z-Score and Percentile charts
            charts.zscoreRatio = new Chart(document.getElementById('chartZscoreRatio').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(zscoreOptions))
            });
            charts.pctRatio = new Chart(document.getElementById('chartPctRatio').getContext('2d'), {
                type: 'line', data: { datasets: [] }, options: JSON.parse(JSON.stringify(pctOptions))
            });

            // Mini chart
            charts.miniSpread = new Chart(document.getElementById('chartMiniSpread').getContext('2d'), {
                type: 'line',
                data: { datasets: [] },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: { display: false },
                        tooltip: {
                            backgroundColor: '#fff', titleColor: '#2c3e50', bodyColor: '#555',
                            borderColor: '#e0e0e0', borderWidth: 1,
                            callbacks: { label: function(ctx) { return ctx.parsed.y.toFixed(0) + ' bps'; } }
                        }
                    },
                    scales: {
                        x: { type: 'time', display: false },
                        y: {
                            grid: { color: '#f0f0f0' },
                            suggestedMin: 0,
                            suggestedMax: 200,
                            ticks: { color: '#95a5a6', font: { size: 9 }, callback: function(v) { return v.toFixed(0) + ' bps'; } }
                        }
                    }
                }
            });
        }

        function getFilteredMiniData(data) {
            if (miniChartPeriod === '10Y') return data;
            const now = new Date();
            let start = new Date();
            switch (miniChartPeriod) {
                case '1M': start.setMonth(now.getMonth() - 1); break;
                case '3M': start.setMonth(now.getMonth() - 3); break;
                case '6M': start.setMonth(now.getMonth() - 6); break;
                case '1Y': start.setFullYear(now.getFullYear() - 1); break;
                case '3Y': start.setFullYear(now.getFullYear() - 3); break;
                case '5Y': start.setFullYear(now.getFullYear() - 5); break;
            }
            const startStr = start.toISOString().split('T')[0];
            return data.filter(d => d.date >= startStr);
        }

        function selectMiniPeriod(period) {
            miniChartPeriod = period;
            updateMiniChart();
        }

        function updateMiniChart() {
            const filteredData = getFilteredMiniData(yieldData);
            const dates = filteredData.map(d => d.date);
            const oasValues = filteredData.map(d => d.corps_oas != null ? d.corps_oas : null).filter(v => v !== null);
            
            // Get current value (last valid)
            let currentOAS = null;
            for (let i = yieldData.length - 1; i >= 0; i--) {
                if (yieldData[i].corps_oas != null) {
                    currentOAS = yieldData[i].corps_oas;
                    break;
                }
            }
            
            // Calculate average for selected period
            const avgOAS = oasValues.length > 0 ? oasValues.reduce((a, b) => a + b, 0) / oasValues.length : 0;
            
            // Update display values
            document.getElementById('miniCurrentValue').textContent = currentOAS != null ? currentOAS.toFixed(0) + ' bps' : '-';
            document.getElementById('miniAvgValue').textContent = avgOAS.toFixed(0) + ' bps';
            
            // Update chart
            charts.miniSpread.data = {
                labels: dates,
                datasets: [{
                    data: filteredData.map(d => d.corps_oas != null ? d.corps_oas : null),
                    borderColor: colors.corps, borderWidth: 1.5, pointRadius: 0, tension: 0.1,
                    fill: { target: 'origin', above: colors.spreadFill, below: colors.spreadFillAlt },
                    spanGaps: true
                }]
            };
            charts.miniSpread.update('none');
        }

        function updateCharts() {
            const allProcessed = calculateAfterTaxYields(yieldData, selectedState);
            const processedData = getFilteredData(allProcessed);
            const dates = processedData.map(d => d.date);
            
            // Find the last row with valid (non-null/non-NaN) corps_yield for current values
            let last = allProcessed[allProcessed.length - 1];
            for (let i = allProcessed.length - 1; i >= 0; i--) {
                if (allProcessed[i].corps_yield != null && !isNaN(allProcessed[i].corps_yield)) {
                    last = allProcessed[i];
                    break;
                }
            }

            // --- After-Tax Yield Comparison ---
            const afterTaxDatasets = [
                {
                    label: 'Corp 0-1Y/1-3Y Avg (After-Tax)',
                    data: processedData.map(d => d.corps_after_tax),
                    borderColor: colors.corps, borderWidth: 2, pointRadius: 0, tension: 0.1, fill: false
                },
                {
                    label: 'Treasury (After-Tax)',
                    data: processedData.map(d => d.treasury_after_tax),
                    borderColor: colors.treasury, borderWidth: 2, pointRadius: 0, tension: 0.1, fill: false
                },
                {
                    label: 'Muni AA 1Y GO',
                    data: processedData.map(d => d.muni_in_state),
                    borderColor: colors.muniIn, borderWidth: 2, pointRadius: 0, tension: 0.1, fill: false
                }
            ];

            if (showOutState) {
                afterTaxDatasets.push({
                    label: 'Muni AA GO 1Y (After State Tax)',
                    data: processedData.map(d => d.muni_out_state),
                    borderColor: colors.muniOut, borderWidth: 2, pointRadius: 0, tension: 0.1, borderDash: [5, 5], fill: false
                });
            }

            charts.yieldComparison.data = { labels: dates, datasets: afterTaxDatasets };
            charts.yieldComparison.update('none');

            // Current values: After-Tax
            var afterTaxItems = [
                { label: 'Corp 0-1/1-3Y Avg', value: last.corps_after_tax.toFixed(2) + '%', color: colors.corps },
                { label: 'Treasury After-Tax', value: last.treasury_after_tax.toFixed(2) + '%', color: colors.treasury },
                { label: 'Muni AA 1Y GO', value: last.muni_in_state.toFixed(2) + '%', color: colors.muniIn }
            ];
            if (showOutState) {
                afterTaxItems.push({ label: 'Muni AA GO 1Y (After State Tax)', value: last.muni_out_state.toFixed(2) + '%', color: colors.muniOut });
            }
            renderCurrentValues('afterTaxValues', afterTaxItems);

            // --- Pre-Tax Yield Comparison (muted colors, dashed lines) ---
            charts.preTax.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Corp 0-1Y/1-3Y Avg',
                        data: processedData.map(d => d.corps_yield),
                        borderColor: colors.corpsMuted, borderWidth: 2, pointRadius: 0, tension: 0.1, fill: false, borderDash: [8, 4]
                    },
                    {
                        label: 'Treasury Yield',
                        data: processedData.map(d => d.treasury_yield),
                        borderColor: colors.treasuryMuted, borderWidth: 2, pointRadius: 0, tension: 0.1, fill: false, borderDash: [8, 4]
                    },
                    {
                        label: 'Muni AA GO 1Y Yield',
                        data: processedData.map(d => d.muni_yield),
                        borderColor: colors.muniMuted, borderWidth: 2, pointRadius: 0, tension: 0.1, fill: false, borderDash: [8, 4]
                    }
                ]
            };
            charts.preTax.update('none');

            renderCurrentValues('preTaxValues', [
                { label: 'Corp 0-1/1-3Y Avg', value: last.corps_yield.toFixed(2) + '%', color: colors.corpsMuted },
                { label: 'Treasury Yield', value: last.treasury_yield.toFixed(2) + '%', color: colors.treasuryMuted },
                { label: 'Muni Yield', value: last.muni_yield.toFixed(2) + '%', color: colors.muniMuted }
            ]);

            // --- Spread: Corp - Muni ---
            const spreadCorpMuni = processedData.map(d => d.spread_corp_muni);
            // Average: optionally exclude COVID dates
            var filteredSpreadCM = spreadCorpMuni.filter((v, i) => !(excludeCovid && isCovidDate(dates[i])));
            var avgCorpMuni = filteredSpreadCM.reduce((a, b) => a + b, 0) / filteredSpreadCM.length;

            charts.spreadCorpMuni.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Corp Pickup over Munis',
                        data: spreadCorpMuni,
                        borderColor: colors.corps, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: { target: 'origin', above: colors.spreadFill, below: colors.spreadFillAlt }
                    },
                    {
                        label: 'Avg (' + avgCorpMuni.toFixed(2) + '%)',
                        data: Array(dates.length).fill(avgCorpMuni),
                        borderColor: colors.mean, borderWidth: 1.5, borderDash: [6, 4], pointRadius: 0, fill: false
                    },
                    {
                        label: 'Zero Line (Breakeven)',
                        data: Array(dates.length).fill(0),
                        borderColor: '#555', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.spreadCorpMuni.update('none');

            var lastSpreadCM = last.spread_corp_muni;
            renderCurrentValues('spreadCorpMuniValues', [
                { label: 'Spread', value: lastSpreadCM.toFixed(2) + '%', color: colors.corps },
                { label: 'Period Avg', value: avgCorpMuni.toFixed(2) + '%', color: colors.mean }
            ]);

            // --- Spread: Treasury - Muni ---
            const spreadTreasuryMuni = processedData.map(d => d.treasury_after_tax - d.muni_in_state);
            var filteredSpreadTM = spreadTreasuryMuni.filter((v, i) => !(excludeCovid && isCovidDate(dates[i])));
            var avgTreasuryMuni = filteredSpreadTM.reduce((a, b) => a + b, 0) / filteredSpreadTM.length;

            charts.spreadTreasuryMuni.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Treasury Pickup over Munis',
                        data: spreadTreasuryMuni,
                        borderColor: colors.treasury, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: { target: 'origin', above: 'rgba(145, 204, 117, 0.12)', below: 'rgba(145, 204, 117, 0.12)' }
                    },
                    {
                        label: 'Avg (' + avgTreasuryMuni.toFixed(2) + '%)',
                        data: Array(dates.length).fill(avgTreasuryMuni),
                        borderColor: colors.mean, borderWidth: 1.5, borderDash: [6, 4], pointRadius: 0, fill: false
                    },
                    {
                        label: 'Zero Line (Breakeven)',
                        data: Array(dates.length).fill(0),
                        borderColor: '#555', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.spreadTreasuryMuni.update('none');

            var lastSpreadTM = last.treasury_after_tax - last.muni_in_state;
            renderCurrentValues('spreadTreasuryMuniValues', [
                { label: 'Spread', value: lastSpreadTM.toFixed(2) + '%', color: colors.treasury },
                { label: 'Period Avg', value: avgTreasuryMuni.toFixed(2) + '%', color: colors.mean }
            ]);

            // --- Corp/Muni Ratio Chart ---
            const ratioData = processedData.map(d => d.corp_muni_ratio);
            const validRatios = ratioData.filter((v, i) => v !== null && !isNaN(v) && !(excludeCovid && isCovidDate(dates[i])));
            const avgRatio = validRatios.length > 0 ? validRatios.reduce((a, b) => a + b, 0) / validRatios.length : 0;

            charts.corpMuniRatio.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Corp After-Tax / Muni Ratio',
                        data: ratioData,
                        borderColor: colors.ratio, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: false
                    },
                    {
                        label: 'Avg (' + avgRatio.toFixed(3) + 'x)',
                        data: Array(dates.length).fill(avgRatio),
                        borderColor: colors.mean, borderWidth: 1.5, borderDash: [6, 4], pointRadius: 0, fill: false
                    },
                    {
                        label: 'Parity (1.0x)',
                        data: Array(dates.length).fill(1.0),
                        borderColor: '#555', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.corpMuniRatio.update('none');

            const lastRatio = last.corp_muni_ratio;
            renderCurrentValues('ratioValues', [
                { label: 'Current Ratio', value: lastRatio != null ? lastRatio.toFixed(3) + 'x' : '-', color: colors.ratio },
                { label: 'Period Avg', value: avgRatio.toFixed(3) + 'x', color: colors.mean }
            ]);

            // --- Z-Score & Percentile Charts ---
            updateZscorePercentileCharts(processedData, dates, last);

            // --- Mini Chart: OAS Spread ---
            updateMiniChart();

            updateRecommendations(allProcessed);
        }

        function toggleCovidExclusion() {
            excludeCovid = !excludeCovid;
            document.getElementById('covidToggleSpreads').classList.toggle('active', excludeCovid);
            document.getElementById('covidToggleRatio').classList.toggle('active', excludeCovid);
            document.getElementById('covidToggleSpreads').textContent = excludeCovid ? 'Include COVID' : 'Exclude COVID';
            document.getElementById('covidToggleRatio').textContent = excludeCovid ? 'Include COVID' : 'Exclude COVID';
            document.getElementById('covidLabelSpreads').style.display = excludeCovid ? 'inline' : 'none';
            document.getElementById('covidLabelRatio').style.display = excludeCovid ? 'inline' : 'none';
            updateCharts();
        }

        function isCovidDate(dateStr) {
            return dateStr >= COVID_START && dateStr <= COVID_END;
        }

        function computeRollingZscoreAndPercentile(spreadArr, datesArr) {
            // Use ALL data in spreadArr as the lookback window
            // (already filtered to the selected period by caller)
            const n = spreadArr.length;
            if (n < 2) return { zscores: [], percentiles: [] };

            const zscores = [];
            const percentiles = [];

            for (let i = 0; i < n; i++) {
                if (spreadArr[i] === null || spreadArr[i] === undefined || isNaN(spreadArr[i])) {
                    zscores.push(null);
                    percentiles.push(null);
                    continue;
                }

                // Use all valid data up to and including index i as the expanding window
                // If excludeCovid is on & dates provided, skip COVID-period values in the window
                let window = [];
                for (let j = 0; j <= i; j++) {
                    const v = spreadArr[j];
                    if (v === null || v === undefined || isNaN(v)) continue;
                    if (excludeCovid && datesArr && isCovidDate(datesArr[j])) continue;
                    window.push(v);
                }
                const wLen = window.length;

                if (wLen < 2) {
                    zscores.push(null);
                    percentiles.push(null);
                    continue;
                }

                const mean = window.reduce((a, b) => a + b, 0) / wLen;
                const variance = window.reduce((a, b) => a + (b - mean) ** 2, 0) / (wLen - 1);
                const std = Math.sqrt(variance);

                const currentVal = spreadArr[i];
                const zscore = std > 0.0001 ? (currentVal - mean) / std : 0;
                zscores.push(zscore);

                // Percentile rank: % of window values <= current value
                const countBelow = window.filter(v => v <= currentVal).length;
                const pctRank = (countBelow / wLen) * 100;
                percentiles.push(pctRank);
            }

            return { zscores, percentiles };
        }

        function renderStatSummary(containerId, items) {
            const container = document.getElementById(containerId);
            if (!container) return;
            container.innerHTML = items.map(item => {
                const cls = item.colorClass || '';
                return '<div class="stat-item">' +
                    '<span class="stat-label">' + item.label + '</span>' +
                    '<span class="stat-value ' + cls + '">' + item.value + '</span>' +
                '</div>';
            }).join('');
        }

        function updateZscorePercentileCharts(processedData, dates, last) {
            const spreadCM = processedData.map(d => d.spread_corp_muni);
            const spreadTM = processedData.map(d => d.treasury_after_tax - d.muni_in_state);

            const cmStats = computeRollingZscoreAndPercentile(spreadCM, dates);
            const tmStats = computeRollingZscoreAndPercentile(spreadTM, dates);

            // Current values (last non-null)
            const lastZscoreCM = cmStats.zscores.filter(v => v !== null).slice(-1)[0] || 0;
            const lastPctCM = cmStats.percentiles.filter(v => v !== null).slice(-1)[0] || 0;
            const lastZscoreTM = tmStats.zscores.filter(v => v !== null).slice(-1)[0] || 0;
            const lastPctTM = tmStats.percentiles.filter(v => v !== null).slice(-1)[0] || 0;

            // --- Corp vs Muni Z-Score ---
            charts.zscoreCorpMuni.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Z-Score',
                        data: cmStats.zscores,
                        borderColor: colors.corps, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: false
                    },
                    {
                        label: 'Zero',
                        data: Array(dates.length).fill(0),
                        borderColor: '#bbb', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.zscoreCorpMuni.update('none');
            renderStatSummary('zscoreCorpMuniStats', [
                { label: 'Current Z-Score', value: lastZscoreCM.toFixed(2), colorClass: lastZscoreCM >= 0 ? 'positive' : 'negative' },
                { label: 'Lookback', value: selectedPeriod }
            ]);

            // --- Corp vs Muni Percentile ---
            charts.pctCorpMuni.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Percentile Rank',
                        data: cmStats.percentiles,
                        borderColor: colors.corps, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: { target: 'origin', above: 'rgba(46, 89, 168, 0.10)' }
                    },
                    {
                        label: '50th Pctl',
                        data: Array(dates.length).fill(50),
                        borderColor: '#bbb', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.pctCorpMuni.update('none');
            renderStatSummary('pctCorpMuniStats', [
                { label: 'Current Percentile', value: lastPctCM.toFixed(1) + '%', colorClass: lastPctCM >= 50 ? 'positive' : 'negative' },
                { label: 'Lookback', value: selectedPeriod }
            ]);

            // --- Treasury vs Muni Z-Score ---
            charts.zscoreTreasuryMuni.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Z-Score',
                        data: tmStats.zscores,
                        borderColor: colors.treasury, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: false
                    },
                    {
                        label: 'Zero',
                        data: Array(dates.length).fill(0),
                        borderColor: '#bbb', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.zscoreTreasuryMuni.update('none');
            renderStatSummary('zscoreTreasuryMuniStats', [
                { label: 'Current Z-Score', value: lastZscoreTM.toFixed(2), colorClass: lastZscoreTM >= 0 ? 'positive' : 'negative' },
                { label: 'Lookback', value: selectedPeriod }
            ]);

            // --- Treasury vs Muni Percentile ---
            charts.pctTreasuryMuni.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Percentile Rank',
                        data: tmStats.percentiles,
                        borderColor: colors.treasury, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: { target: 'origin', above: 'rgba(39, 174, 96, 0.10)' }
                    },
                    {
                        label: '50th Pctl',
                        data: Array(dates.length).fill(50),
                        borderColor: '#bbb', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.pctTreasuryMuni.update('none');
            renderStatSummary('pctTreasuryMuniStats', [
                { label: 'Current Percentile', value: lastPctTM.toFixed(1) + '%', colorClass: lastPctTM >= 50 ? 'positive' : 'negative' },
                { label: 'Lookback', value: selectedPeriod }
            ]);

            // --- Corp/Muni Ratio Z-Score & Percentile ---
            const ratioArr = processedData.map(d => d.corp_muni_ratio).map(v => (v !== null && !isNaN(v)) ? v : null);
            // Filter nulls for computation but keep indices aligned
            const ratioClean = ratioArr.map(v => v === null ? NaN : v);
            const ratioStats = computeRollingZscoreAndPercentile(ratioClean.map(v => isNaN(v) ? null : v), dates);

            const lastZscoreR = ratioStats.zscores.filter(v => v !== null).slice(-1)[0] || 0;
            const lastPctR = ratioStats.percentiles.filter(v => v !== null).slice(-1)[0] || 0;

            charts.zscoreRatio.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Z-Score',
                        data: ratioStats.zscores,
                        borderColor: colors.ratio, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: false
                    },
                    {
                        label: 'Zero',
                        data: Array(dates.length).fill(0),
                        borderColor: '#bbb', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.zscoreRatio.update('none');
            renderStatSummary('zscoreRatioStats', [
                { label: 'Current Z-Score', value: lastZscoreR.toFixed(2), colorClass: lastZscoreR >= 0 ? 'positive' : 'negative' },
                { label: 'Lookback', value: selectedPeriod }
            ]);

            charts.pctRatio.data = {
                labels: dates,
                datasets: [
                    {
                        label: 'Percentile Rank',
                        data: ratioStats.percentiles,
                        borderColor: colors.ratio, borderWidth: 2, pointRadius: 0, tension: 0.1,
                        fill: { target: 'origin', above: colors.ratioFill }
                    },
                    {
                        label: '50th Pctl',
                        data: Array(dates.length).fill(50),
                        borderColor: '#bbb', borderWidth: 1, borderDash: [3, 3], pointRadius: 0, fill: false
                    }
                ]
            };
            charts.pctRatio.update('none');
            renderStatSummary('pctRatioStats', [
                { label: 'Current Percentile', value: lastPctR.toFixed(1) + '%', colorClass: lastPctR >= 50 ? 'positive' : 'negative' },
                { label: 'Lookback', value: selectedPeriod }
            ]);
        }

        function updateRecommendations(data) {
            const stateData = STATE_TAX_DATA.find(s => s.State_Code === selectedState);
            const lastData = data[data.length - 1];
            const stateRate = stateData['2025'] || 0;

            const recommendations = [];

            const corpPickup = lastData.spread_corp_muni;
            const treasuryPickup = lastData.treasury_after_tax - lastData.muni_in_state;

            if (corpPickup > 0) {
                recommendations.push({
                    text: '<strong>Corporates yield ' + corpPickup.toFixed(2) + '% more</strong> than in-state munis after tax for ' + stateData.State + ' residents. This pickup compensates for additional credit risk.',
                    cls: 'positive'
                });
            } else {
                recommendations.push({
                    text: '<strong>In-state munis yield ' + Math.abs(corpPickup).toFixed(2) + '% more</strong> than corporates after tax for ' + stateData.State + ' residents. Munis offer both yield advantage and lower credit risk.',
                    cls: 'negative'
                });
            }

            if (stateRate >= 10) {
                recommendations.push({
                    text: '<strong>Very high state tax (' + stateRate.toFixed(1) + '%)</strong> makes in-state munis significantly more attractive. Tax shield provides ' + (stateRate * lastData.muni_yield / 100).toFixed(2) + '% yield advantage.',
                    cls: 'warning'
                });
            } else if (stateRate >= 6) {
                recommendations.push({
                    text: '<strong>Moderate-high state tax (' + stateRate.toFixed(1) + '%)</strong> provides meaningful muni tax advantage. Evaluate credit quality alongside tax benefit.',
                    cls: ''
                });
            } else if (stateRate > 0) {
                recommendations.push({
                    text: '<strong>Lower state tax (' + stateRate.toFixed(1) + '%)</strong> reduces muni advantage. Focus on credit quality and duration rather than tax optimization.',
                    cls: ''
                });
            } else {
                recommendations.push({
                    text: '<strong>No state income tax.</strong> In-state and out-of-state munis have identical tax treatment. Federal tax exemption is the only benefit vs taxable bonds.',
                    cls: 'positive'
                });
            }

            if (treasuryPickup > 0.1) {
                recommendations.push({
                    text: '<strong>Treasuries yield ' + treasuryPickup.toFixed(2) + '% more</strong> than in-state munis after tax. For risk-averse clients, Treasuries offer better value with zero credit risk.',
                    cls: ''
                });
            } else if (treasuryPickup < -0.1) {
                recommendations.push({
                    text: '<strong>In-state munis yield ' + Math.abs(treasuryPickup).toFixed(2) + '% more</strong> than Treasuries after tax. Munis provide yield enhancement with modest credit risk.',
                    cls: ''
                });
            }

            if (!stateData.Muni_In_State_Exempt) {
                recommendations.push({
                    text: '<strong>' + stateData.State + ':</strong> All municipal bonds are taxed at state level. In-state munis have no tax advantage over out-of-state munis - diversify freely.',
                    cls: 'warning'
                });
            }

            document.getElementById('recommendationList').innerHTML = recommendations
                .map(function(r) { return '<li class="' + r.cls + '">' + r.text + '</li>'; })
                .join('');
        }

        function updateDashboard() {
            updateTaxInfo();
            updateCharts();
        }

        // ====================================================================
        // INIT
        // ====================================================================
        function init() {
            populateStateButtons();
            populateIndexSubtitles();
            yieldData = EMBEDDED_YIELD_DATA;
            initCharts();
            selectState('CA');
        }

        function populateIndexSubtitles() {
            const subtitleHTML = '<span>Corp: ' + INDEX_NAMES.corps + '</span>' +
                '<span>Treasury: ' + INDEX_NAMES.treasury + '</span>' +
                '<span>Muni AA GO 1Y: ' + INDEX_NAMES.muni + '</span>';
            ['subtitleAfterTax', 'subtitlePreTax', 'subtitlePickup'].forEach(function(id) {
                var el = document.getElementById(id);
                if (el) el.innerHTML = subtitleHTML;
            });
        }

        document.addEventListener('DOMContentLoaded', init);
    </script>
</body>
</html>'''

    # --- Replace placeholders and write ---
    html_content = html_template
    html_content = html_content.replace('PLACEHOLDER_STATE_TAX_DATA', state_tax_json)
    html_content = html_content.replace('PLACEHOLDER_YIELD_DATA', yield_data_json)
    html_content = html_content.replace('PLACEHOLDER_INDEX_NAMES', index_names_json)
    html_content = html_content.replace('PLACEHOLDER_LAST_DATE', last_date_str)

    with open(output_path, 'w') as f:
        f.write(html_content)

    print(f"Dashboard generated: {output_path}")
    return output_path

# ============================================================================
# MAIN EXECUTION
# ============================================================================

def main():
    print("=" * 60)
    print("State Tax-Adjusted Fixed Income Dashboard Generator")
    print("=" * 60)

    # Load state tax rates
    print("\n1. Loading state tax rates...")
    state_tax_df = load_state_tax_rates()
    print(f"   Loaded {len(state_tax_df)} states/regions")

    # Load yield data
    print("\n2. Loading yield data...")
    yield_df = load_yield_data()
    print(f"   Loaded {len(yield_df)} data points")
    print(f"   Date range: {yield_df.index.min()} to {yield_df.index.max()}")

    # Generate dashboard
    print("\n3. Generating HTML dashboard...")
    output_path = generate_html_dashboard(yield_df, state_tax_df)

    # Export verification CSV (default state: CA)
    #print("\n4. Exporting verification CSV...")
    #csv_path = export_verification_csv(yield_df, state_tax_df, state_code='CA')

    print("\n" + "=" * 60)
    print("Dashboard generation complete!")
    print(f"Output file: {output_path}")
    print("=" * 60)

    return output_path

if __name__ == "__main__":
    main()
