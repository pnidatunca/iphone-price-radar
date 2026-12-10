# Power BI report

A static export of the project's Power BI report, refreshed on 10.12.2026 with data from 12.10 to 9.12.2026
(8.12.2026 is missing, see the [data card](../docs/data_card.md)). Power BI Desktop imports the dbt marts through the
read-only role; [docs/power_bi.md](../docs/power_bi.md) describes the model and every measure. The `.pbix` file stays
out of the repository because it holds offer-level data, and sellers appear only as anonymous labels ("Seller N",
numbered in the order they were first seen).

## 1. Overview

The newest day's offers and median prices, and the price index in TL and dollars (base period = 100). On 9.12 the
index stood at about 97 in TL and 94 in dollars: TL prices fell less than dollar prices because the lira lost value
over the period. Medians move with the mix of models on sale; the index, a fixed basket renewed monthly, does not.

![Overview: cards for 9.12.2026 (1,859 offers, 86 more than 7 days earlier, median 58,000 TL and $1,137, index -0.9% over 7 days and -3.1% over a month) above the TL and USD price index since mid-October.](power_bi/1-overview.png)

## 2. Model explorer

One model's median price over time by condition (here iPhone 13 Pro, 128 GB), the depreciation curve (price over the
US launch price by age, Mükemmel offers of the last 7 days) and what each condition costs against Mükemmel within the
same seller, device and day: Premium is priced like Mükemmel, Premium+ 3.4% above it, Çok İyi and İyi 5–6% below.

![Model explorer: median price of the iPhone 13 Pro 128 GB by condition since October; Pro models' price over the US launch price falling from about 2.2 at one year to 0.2 at nine years; condition differences against Mükemmel.](power_bi/2-model-explorer.png)

## 3. Sellers

Each seller's offers a day against its prices relative to the segment's median seller, the 15 largest sellers with
how often they are the cheapest in a segment, and the spread of prices between sellers (interquartile range over the
median, segments with four or more offers), which widened from 11% in mid-October to 16% in December.

![Sellers: a scatter of anonymous sellers by offers a day (log scale) and price against the segment's median seller, a table of the 15 largest sellers, and the price spread between sellers rising from 11% to 16%.](power_bi/3-sellers.png)

## 4. Market dynamics

How offers change and leave the list: 0.65 price changes per offer a week, 42.2% of offers cut at least once, a
median of 7 days on sale for offers that have left the list, the offers on sale by series, and days on sale by
condition. An offer that leaves the list is not necessarily sold.

![Market dynamics: cards (0.65 price changes per offer a week, 42.2% cut at least once, 7 median days on sale), offers on sale by series since October, and median days on sale by condition.](power_bi/4-market-dynamics.png)
