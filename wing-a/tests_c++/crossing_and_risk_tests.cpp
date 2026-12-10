// ─────────────────────────────────────────────────────────────────────────────
//  QUOTE-CROSSING & C++ RISK MANAGER INTEGRATION TESTS (CI/CD SUITE)
//
//  Verifies the exact paper-trading crossing contract documented in README.md:
//  1. Resting limit orders fill when an external market-depth quote crosses
//     our price, recording `our_side` (our position delta) separately from
//     `taker_side` (the synthetic counterparty aggressor).
//  2. Non-crossing quotes update FlatOrderBook without triggering false fills.
//  3. Partial quote crossings leave residual resting quantity in both books.
//  4. C++ RiskManager enforces order-size, position, rate, and daily-loss
//     circuit-breaker limits using `Trade::our_side`.
// ─────────────────────────────────────────────────────────────────────────────

#include "book_router.hpp"
#include "order_book.hpp"
#include "risk_manager.hpp"

#include <iostream>
#include <string>
#include <vector>

static int tests_passed = 0;
static int tests_failed = 0;

#define CHECK(expr)                                                            \
  do {                                                                         \
    if (!(expr)) {                                                             \
      std::cerr << "FAIL [" << __FILE__ << ":" << __LINE__ << "] " << #expr    \
                << "\n";                                                       \
      ++tests_failed;                                                          \
    } else {                                                                   \
      ++tests_passed;                                                          \
    }                                                                          \
  } while (0)

#define TEST(name)                                                             \
  static void name();                                                          \
  struct _reg_##name {                                                         \
    _reg_##name() { name(); }                                                  \
  } _reg_inst_##name;                                                          \
  static void name()

namespace {

Order make_limit(Side side, int64_t price_bps, uint32_t qty,
                 const std::string &sym = "AAPL") {
  Order o{};
  o.symbol = sym;
  o.side = side;
  o.type = OrderType::LIMIT;
  o.price_bps = price_bps;
  o.quantity = qty;
  o.filled_qty = 0;
  o.status = OrderStatus::NEW;
  return o;
}

RiskLimits default_test_limits() {
  RiskLimits lim{};
  lim.max_position_per_symbol = 500;
  lim.max_total_notional_bps = 500000000;
  lim.max_order_size = 200;
  lim.max_orders_per_second = 5;
  lim.max_loss_bps = 1000000; // $100.00 max daily loss
  lim.max_concentration = 0.40;
  return lim;
}

} // namespace

TEST(crossing_resting_buy_fills_at_our_limit_with_our_side_buy) {
  std::vector<Trade> fills;
  BookRouter router("AAPL", 1890000,
                    [&fills](const Trade &t) { fills.push_back(t); });

  // Place our resting BUY 100 @ $189.00 (1,890,000 bps)
  uint64_t oid = router.submit(make_limit(Side::BUY, 1890000, 100));
  CHECK(router.find_order(oid).has_value());
  CHECK(fills.empty());

  // Market ASK at $189.10 does NOT cross our $189.00 bid
  router.on_market_depth(Side::SELL, 1891000, 150);
  CHECK(fills.empty());
  CHECK(router.find_order(oid).has_value());

  // Market ASK drops to $188.95 -> crosses our resting BUY!
  router.on_market_depth(Side::SELL, 1889500, 150);
  CHECK(fills.size() == 1);
  CHECK(fills[0].quantity == 100);
  CHECK(fills[0].price_bps == 1890000); // Fills at resting maker limit price
  CHECK(fills[0].our_side == Side::BUY);
  CHECK(fills[0].taker_side == Side::SELL);
  CHECK(!router.find_order(oid).has_value()); // Order completed & removed
}

TEST(crossing_resting_sell_partial_then_full_fill) {
  std::vector<Trade> fills;
  BookRouter router("MSFT", 4150000,
                    [&fills](const Trade &t) { fills.push_back(t); });

  uint64_t oid = router.submit(make_limit(Side::SELL, 4150000, 100));

  // Partial crossing: external market BID for 40 shares @ $415.20
  router.on_market_depth(Side::BUY, 4152000, 40);
  CHECK(fills.size() == 1);
  CHECK(fills[0].quantity == 40);
  CHECK(fills[0].our_side == Side::SELL);
  CHECK(fills[0].taker_side == Side::BUY);

  auto resting = router.find_order(oid);
  CHECK(resting.has_value());
  CHECK(resting->get().remaining() == 60);
  CHECK(resting->get().status == OrderStatus::PARTIALLY_FILLED);

  // Remaining 60 shares filled on next crossing tick
  router.on_market_depth(Side::BUY, 4150000, 100);
  CHECK(fills.size() == 2);
  CHECK(fills[1].quantity == 60);
  CHECK(fills[1].our_side == Side::SELL);
  CHECK(!router.find_order(oid).has_value());
}

TEST(risk_manager_gates_and_daily_loss_circuit_breaker) {
  RiskManager risk(default_test_limits());

  // 1. Oversized order rejected (> 200)
  auto big = risk.check(make_limit(Side::BUY, 1890000, 250));
  CHECK(!big.approved());
  CHECK(big.reason == RiskManager::RejectionReason::ORDER_SIZE);

  // 2. Normal order approved
  auto ok = risk.check(make_limit(Side::BUY, 1890000, 100));
  CHECK(ok.approved());

  // 3. Simulate opening long 450 shares @ $200.00 (2,000,000 bps)
  Trade open_trade{};
  open_trade.symbol = "AAPL";
  open_trade.price_bps = 2000000;
  open_trade.quantity = 450;
  open_trade.our_side = Side::BUY;
  open_trade.taker_side = Side::SELL;
  risk.on_trade(open_trade, open_trade.our_side);

  const Position *pos = risk.get_position("AAPL");
  CHECK(pos != nullptr);
  CHECK(pos->net_quantity == 450);

  // Buying 100 more would push net position to 550 > 500 max_position_per_symbol
  auto pos_breach = risk.check(make_limit(Side::BUY, 2000000, 100));
  CHECK(!pos_breach.approved());
  CHECK(pos_breach.reason == RiskManager::RejectionReason::POSITION_LIMIT);

  // 4. Close 200 shares at $190.00 (1,900,000 bps) -> realised loss of $2,000
  //    (20,000,000 bps > 1,000,000 max_loss_bps) -> trips circuit breaker!
  Trade loss_trade{};
  loss_trade.symbol = "AAPL";
  loss_trade.price_bps = 1900000;
  loss_trade.quantity = 200;
  loss_trade.our_side = Side::SELL;
  loss_trade.taker_side = Side::BUY;
  risk.on_trade(loss_trade, loss_trade.our_side);

  CHECK(risk.is_halted());
  auto halted_check = risk.check(make_limit(Side::SELL, 1900000, 10));
  CHECK(!halted_check.approved());
  CHECK(halted_check.reason == RiskManager::RejectionReason::LOSS_LIMIT);

  // 5. reset_daily() clears halt
  risk.reset_daily();
  CHECK(!risk.is_halted());
}

TEST(risk_manager_enforces_rate_limit_within_window) {
  RiskLimits lim = default_test_limits();
  lim.max_orders_per_second = 3;
  RiskManager risk(lim);

  Order small = make_limit(Side::BUY, 1000000, 10);
  CHECK(risk.check(small).approved());
  CHECK(risk.check(small).approved());
  CHECK(risk.check(small).approved());

  auto fourth = risk.check(small);
  CHECK(!fourth.approved());
  CHECK(fourth.reason == RiskManager::RejectionReason::RATE_LIMIT);
}

int main() {
  std::cout << "CrossingAndRiskTests: " << tests_passed << " passed, "
            << tests_failed << " failed\n";
  return (tests_failed == 0) ? 0 : 1;
}
