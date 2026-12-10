"""URL builders + an honest register of how well each endpoint is known.

verification levels
-------------------
recorded_sample : a real response sample exists in a third-party open-source
                  repository's test-data (5j9/tsetmc) and our parser is written
                  against that exact structure.
documented      : listed by third-party docs / client libraries, but we have not
                  seen a recorded response; wrapper keys may differ.
NOTHING here was verified live from the build environment (TSETMC is not
reachable from it) - run `python tools/discover.py` on your machine.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from config import Config


@dataclass(frozen=True)
class EndpointInfo:
    name: str
    template: str
    base: str
    verification: str
    notes: str


ENDPOINTS: dict[str, EndpointInfo] = {e.name: e for e in [
    EndpointInfo("instrument_search", "Instrument/GetInstrumentSearch/{text}", "api", "documented",
                 "wrapper key 'instrumentSearch' (client library 5j9/tsetmc)"),
    EndpointInfo("market_watch", "ClosingPrice/GetMarketWatch?market=0&industrialGroup=&paperTypes[0..8]&showTraded=false&withBestLimits=false&hEven=0&RefID=0",
                 "api", "recorded_sample", "wrapper key 'marketwatch'; rows have insCode, lva(symbol), lvc(name), insID(ISIN)"),
    EndpointInfo("instrument_identity", "Instrument/GetInstrumentIdentity/{insCode}", "api", "recorded_sample",
                 "wrapper 'instrumentIdentity'; nested sector.cSecVal/lSecVal = industry code/name and subSector.cSoSecVal/lSoSecVal = sub-industry code/name. zTitad is not used as dated/current shares"),
    EndpointInfo("codal_dividend_search", "https://search.codal.ir/api/search/v2/q?Symbol={symbol}&PageNumber={page}", "external", "first_party_search_api",
                 "CODAL website search API; first-page notice discovery. Report fields are parsed separately from the official Excel export; Ex-date is not inferred. Not a documented stable public API."),
    EndpointInfo("codal_dividend_excel", "https://excel.codal.ir/service/Excel/GetAll/{letterSerial}/0", "external", "first_party_report_export",
                 "CODAL Excel report export; HTML tables for modern reports and legacy binary files for older reports. Parsed fields require explicit labels; unsupported payloads remain unverified."),
    EndpointInfo("instrument_info", "Instrument/GetInstrumentInfo/{insCode}", "api", "recorded_sample",
                 "wrapper 'instrumentInfo'; zTitad = CURRENT issued shares (1.05e12 in the FMELLI sample); ETF fields etfIssuedUnit / etfUnitDeven / nav"),
    EndpointInfo("instrument_history", "Instrument/GetInstrumentHistory/{insCode}/{dEven}", "api", "recorded_sample",
                 "wrapper 'instrumentHistory'; zTitad = issued shares/units AS OF dEven (1e8 for a fund on 20220222)"),
    EndpointInfo("fund_in_detail", "Fund/GetFundInDetail/{regNo}", "api", "recorded_sample",
                 "wrapper 'fund': units, retInvNo/insInvNo (0 in samples => not provided), initiationDate, stats[recordDate,navSub,netAsset,navStat,navRed]. regNo is NOT linked to insCode by the source"),
    EndpointInfo("index_history", "Index/GetIndexB2History/{indexCode}", "api", "third_party_documented",
                 "wrapper key 'indexB2'; daily index values dEven/xNivInuClMresIbs, low and high fields"),
    EndpointInfo("selected_indices", "Index/GetIndexB1LastAll/SelectedIndexes/{flow}", "api", "third_party_documented",
                 "latest selected TSE/IFB index list; wrapper key 'indexB1'"),
    EndpointInfo("legacy_trade_history", "InstTradeHistory.aspx?i={insCode}&Top={top}&A={0|1}", "legacy", "recorded_sample",
                 "text rows 'date@pmax@pmin@pc@pl@pf@py@tval@tvol@tno;' (A=1 includes no-trade days); used as an independent price-depth cross-check"),
    EndpointInfo("closing_price_daily_list", "ClosingPrice/GetClosingPriceDailyList/{insCode}/{top}", "api", "recorded_sample",
                 "top=0 returns all days (community doc); wrapper key 'closingPriceDaily'"),
    EndpointInfo("price_adjust_list", "ClosingPrice/GetPriceAdjustList/{insCode}", "api", "recorded_sample",
                 "wrapper key 'priceAdjust'; corporateTypeCode was null in the recorded sample"),
    EndpointInfo("instrument_share_change", "Instrument/GetInstrumentShareChange/{insCode}", "api", "documented",
                 "fields DEven/NumberOfShareOld/NumberOfShareNew come from the official TsePublic web-service docs; REST wrapper key NOT seen"),
    EndpointInfo("shareholder_last", "Shareholder/GetInstrumentShareHolderLast/{insCode}", "api", "recorded_sample",
                 "wrapper key 'shareHolder'; in the sample shareHolderID=0 and shareHolderShareID!=0"),
    EndpointInfo("shareholders_on_date", "Shareholder/{insCode}/{dEven}", "api", "recorded_sample",
                 "wrapper key 'shareShareholder'; sample for D returned rows labelled D and D+1; shareHolderID!=0, shareHolderShareID=0"),
    EndpointInfo("shareholder_history", "Shareholder/GetShareHolderHistory/{insCode}/{shareHolderShareID}/{days}", "api", "recorded_sample",
                 "wrapper key 'shareHolder'; rows carry NO identity (id 0, name null) - identity comes from the request. "
                 "A community list documents the 3rd param as :DEven/:Top; the library and its test use it as 'days'"),
    EndpointInfo("shareholder_companies", "Shareholder/GetShareHolderCompanyList/{shareHolderShareID}", "api", "recorded_sample",
                 "wrapper key 'shareHolderShare' -> other holdings of a holder"),
    EndpointInfo("legacy_shareholder", "ShareHolder.aspx?i={holderCode},{cIsin}", "legacy", "recorded_sample",
                 "text: 'YYYYMMDD,shares;...#insCode,name,shares,percent;...'"),
]}


def _api(cfg: Config, path: str) -> str:
    return cfg.api_base + path


def instrument_search(cfg: Config, text: str) -> str:
    return _api(cfg, f"Instrument/GetInstrumentSearch/{quote(text, safe='')}")


def market_watch(cfg: Config) -> str:
    q = "&".join(f"paperTypes%5B{i}%5D={i + 1}" for i in range(9))
    return _api(cfg, f"ClosingPrice/GetMarketWatch?market=0&industrialGroup=&{q}"
                     "&showTraded=false&withBestLimits=false&hEven=0&RefID=0")


def instrument_identity(cfg: Config, ins_code: str) -> str:
    return _api(cfg, f"Instrument/GetInstrumentIdentity/{ins_code}")


def closing_price_daily_list(cfg: Config, ins_code: str, top: int = 0) -> str:
    return _api(cfg, f"ClosingPrice/GetClosingPriceDailyList/{ins_code}/{top}")


def price_adjust_list(cfg: Config, ins_code: str) -> str:
    return _api(cfg, f"ClosingPrice/GetPriceAdjustList/{ins_code}")


def instrument_share_change(cfg: Config, ins_code: str) -> str:
    return _api(cfg, f"Instrument/GetInstrumentShareChange/{ins_code}")


def shareholder_last(cfg: Config, ins_code: str) -> str:
    return _api(cfg, f"Shareholder/GetInstrumentShareHolderLast/{ins_code}")


def shareholders_on_date(cfg: Config, ins_code: str, deven: int) -> str:
    return _api(cfg, f"Shareholder/{ins_code}/{deven}")


def shareholder_history(cfg: Config, ins_code: str, share_id: int, days: int) -> str:
    return _api(cfg, f"Shareholder/GetShareHolderHistory/{ins_code}/{share_id}/{days}")


def shareholder_companies(cfg: Config, share_id: int) -> str:
    return _api(cfg, f"Shareholder/GetShareHolderCompanyList/{share_id}")


def legacy_shareholder(cfg: Config, holder_code: int, cisin: str) -> str:
    return f"{cfg.legacy_base}ShareHolder.aspx?i={holder_code},{cisin}"


def instrument_info(cfg: Config, ins_code: str) -> str:
    return _api(cfg, f"Instrument/GetInstrumentInfo/{ins_code}")


def instrument_history(cfg: Config, ins_code: str, deven: int) -> str:
    return _api(cfg, f"Instrument/GetInstrumentHistory/{ins_code}/{deven}")


def fund_in_detail(cfg: Config, reg_no: int) -> str:
    return _api(cfg, f"Fund/GetFundInDetail/{reg_no}")


def index_history(cfg: Config, index_code: str) -> str:
    return _api(cfg, f"Index/GetIndexB2History/{index_code}")


def selected_indices(cfg: Config, flow: int = 1) -> str:
    if flow not in (1, 2):
        raise ValueError("index flow must be 1 (TSE) or 2 (IFB)")
    return _api(cfg, f"Index/GetIndexB1LastAll/SelectedIndexes/{flow}")


def legacy_trade_history(cfg: Config, ins_code: str, top: int = 999999, all_days: bool = True) -> str:
    return f"{cfg.legacy_base}InstTradeHistory.aspx?i={ins_code}&Top={top}&A={int(all_days)}"
