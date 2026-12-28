/**
 * DUB.SAR 1.0 — Native Runtime Implementation (Stage 4).
 */

#include "dubsar_runtime.h"
#include <errno.h>
#include <limits.h>

dubsar_env_t g_dubsar_env = {NULL, 0};

/* ==============================================================================
 * 1. Exact Bounded 64-Bit Rational Type (Traps on Overflow)
 * ============================================================================== */

static void dubsar_overflow_trap(const char *op) {
    fprintf(stderr, "DUB.SAR Error: Rational arithmetic overflow in %s (exceeds 64-bit signed integer bounds)\n", op);
    exit(1);
}

static void dubsar_div_zero_trap(const char *msg) {
    fprintf(stderr, "DUB.SAR Error: %s\n", msg);
    exit(1);
}

static uint64_t dubsar_u64_abs(int64_t v) {
    return v < 0 ? (uint64_t)(-(v + 1)) + 1ULL : (uint64_t)v;
}

static uint64_t dubsar_gcd_u64(uint64_t a, uint64_t b) {
    while (b != 0) {
        uint64_t temp = b;
        b = a % b;
        a = temp;
    }
    return a == 0 ? 1ULL : a;
}

static int u64_mul_overflow(uint64_t a, uint64_t b, uint64_t *out) {
    if (a != 0 && b > UINT64_MAX / a) return 1;
    *out = a * b;
    return 0;
}

static dubsar_rat_t dubsar_rat_pack_u64(uint64_t num, uint64_t den, int neg, const char *op) {
    if (den == 0) {
        dubsar_div_zero_trap("Division by zero");
    }
    if (num == 0) {
        return (dubsar_rat_t){0, 1};
    }
    uint64_t g = dubsar_gcd_u64(num, den);
    num /= g;
    den /= g;
    if (den > (uint64_t)INT64_MAX) {
        dubsar_overflow_trap(op);
    }
    if (neg) {
        if (num > (uint64_t)INT64_MAX + 1ULL) {
            dubsar_overflow_trap(op);
        }
        int64_t sn = (num == (uint64_t)INT64_MAX + 1ULL) ? INT64_MIN : -(int64_t)num;
        return (dubsar_rat_t){sn, (int64_t)den};
    }
    if (num > (uint64_t)INT64_MAX) {
        dubsar_overflow_trap(op);
    }
    return (dubsar_rat_t){(int64_t)num, (int64_t)den};
}

int64_t dubsar_gcd(int64_t a, int64_t b) {
    uint64_t g = dubsar_gcd_u64(dubsar_u64_abs(a), dubsar_u64_abs(b));
    if (g > (uint64_t)INT64_MAX) {
        dubsar_overflow_trap("gcd");
    }
    return (int64_t)g;
}

#if DUBSAR_HAS_INT128
static dubsar_uint128_t dubsar_u128_abs(dubsar_int128_t v) {
    return v < 0 ? (dubsar_uint128_t)(-(v + 1)) + (dubsar_uint128_t)1 : (dubsar_uint128_t)v;
}

static dubsar_uint128_t dubsar_gcd_u128(dubsar_uint128_t a, dubsar_uint128_t b) {
    while (b != 0) {
        dubsar_uint128_t temp = b;
        b = a % b;
        a = temp;
    }
    return a == 0 ? (dubsar_uint128_t)1 : a;
}
#else
static void dubsar_u64_mul_wide(uint64_t a, uint64_t b, uint64_t *hi_out, uint64_t *lo_out) {
    uint64_t a_lo = a & 0xffffffffULL;
    uint64_t a_hi = a >> 32;
    uint64_t b_lo = b & 0xffffffffULL;
    uint64_t b_hi = b >> 32;
    uint64_t p0 = a_lo * b_lo;
    uint64_t p1 = a_lo * b_hi;
    uint64_t p2 = a_hi * b_lo;
    uint64_t p3 = a_hi * b_hi;
    uint64_t mid = (p0 >> 32) + (p1 & 0xffffffffULL) + (p2 & 0xffffffffULL);
    *lo_out = (p0 & 0xffffffffULL) | (mid << 32);
    *hi_out = p3 + (p1 >> 32) + (p2 >> 32) + (mid >> 32);
}

static void dubsar_u128_divrem_u64(uint64_t hi, uint64_t lo, uint64_t d,
                                   uint64_t *q_hi_out, uint64_t *q_lo_out, uint64_t *rem_out) {
    uint64_t q_hi = hi / d;
    uint64_t rem = hi % d;
    uint64_t q_lo = 0;
    for (int bit = 63; bit >= 0; --bit) {
        uint64_t in_bit = (lo >> bit) & 1ULL;
        int carry = (rem >> 63) != 0;
        rem = (rem << 1) | in_bit;
        if (carry || rem >= d) {
            rem -= d;
            q_lo |= (1ULL << bit);
        }
    }
    *q_hi_out = q_hi;
    *q_lo_out = q_lo;
    *rem_out = rem;
}
#endif

static void dubsar_u64_mul60_divmod(uint64_t a, uint64_t d, uint64_t *q_out, uint64_t *r_out) {
#if DUBSAR_HAS_INT128
    dubsar_uint128_t prod = (dubsar_uint128_t)a * (dubsar_uint128_t)60;
    *q_out = (uint64_t)(prod / (dubsar_uint128_t)d);
    *r_out = (uint64_t)(prod % (dubsar_uint128_t)d);
#else
    uint64_t q = 0;
    uint64_t r = 0;
    uint64_t acc_q = 0;
    uint64_t acc_r = a;
    unsigned int k = 60U;
    while (k > 0U) {
        if (k & 1U) {
            q += acc_q;
            if (r >= d - acc_r) {
                q++;
                r -= (d - acc_r);
            } else {
                r += acc_r;
            }
        }
        k >>= 1U;
        if (k > 0U) {
            acc_q *= 2U;
            if (acc_r >= d - acc_r) {
                acc_q++;
                acc_r -= (d - acc_r);
            } else {
                acc_r += acc_r;
            }
        }
    }
    *q_out = q;
    *r_out = r;
#endif
}

dubsar_rat_t dubsar_rat_make(int64_t num, int64_t den) {
    dubsar_rat_t r = {num, den};
    return dubsar_rat_reduce(r);
}

dubsar_rat_t dubsar_rat_reduce(dubsar_rat_t r) {
    if (r.den == 0) {
        dubsar_div_zero_trap("Division by zero");
    }
    if (r.num == 0) {
        return (dubsar_rat_t){0, 1};
    }
    int neg = (r.num < 0) ^ (r.den < 0);
    return dubsar_rat_pack_u64(dubsar_u64_abs(r.num), dubsar_u64_abs(r.den), neg, "rational reduction");
}

#if DUBSAR_HAS_INT128
/* Pack an exact 128-bit rational into int64. Never halves or clamps; traps on overflow. */
static dubsar_rat_t dubsar_rat_pack(dubsar_int128_t num, dubsar_int128_t den, const char *op) {
    if (den == 0) {
        dubsar_div_zero_trap("Division by zero");
    }
    if (num == 0) {
        return (dubsar_rat_t){0, 1};
    }
    int neg = (num < 0) ^ (den < 0);
    dubsar_uint128_t un = dubsar_u128_abs(num);
    dubsar_uint128_t ud = dubsar_u128_abs(den);
    dubsar_uint128_t g = dubsar_gcd_u128(un, ud);
    un /= g;
    ud /= g;
    if (ud > (dubsar_uint128_t)INT64_MAX) {
        dubsar_overflow_trap(op);
    }
    if (neg) {
        if (un > (dubsar_uint128_t)INT64_MAX + (dubsar_uint128_t)1) {
            dubsar_overflow_trap(op);
        }
        int64_t sn = (un == (dubsar_uint128_t)INT64_MAX + (dubsar_uint128_t)1) ? INT64_MIN : -(int64_t)un;
        return (dubsar_rat_t){sn, (int64_t)ud};
    }
    if (un > (dubsar_uint128_t)INT64_MAX) {
        dubsar_overflow_trap(op);
    }
    return (dubsar_rat_t){(int64_t)un, (int64_t)ud};
}
#else
static dubsar_rat_t dubsar_rat_add_signed(dubsar_rat_t a, dubsar_rat_t b, int flip_b, const char *op) {
    a = dubsar_rat_reduce(a);
    b = dubsar_rat_reduce(b);
    if (a.num == 0) {
        int nb = (b.num < 0) ^ flip_b;
        return dubsar_rat_pack_u64(dubsar_u64_abs(b.num), (uint64_t)b.den, nb, op);
    }
    if (b.num == 0) {
        return a;
    }
    uint64_t un1 = dubsar_u64_abs(a.num);
    uint64_t ud1 = (uint64_t)a.den;
    uint64_t un2 = dubsar_u64_abs(b.num);
    uint64_t ud2 = (uint64_t)b.den;
    int s1 = a.num < 0;
    int s2 = (b.num < 0) ^ flip_b;

    uint64_t g = dubsar_gcd_u64(ud1, ud2);
    uint64_t d1 = ud2 / g;
    uint64_t d2 = ud1 / g;

    uint64_t t1_hi, t1_lo, t2_hi, t2_lo;
    dubsar_u64_mul_wide(un1, d1, &t1_hi, &t1_lo);
    dubsar_u64_mul_wide(un2, d2, &t2_hi, &t2_lo);

    uint64_t sum_hi, sum_lo;
    int sum_neg;
    if (s1 == s2) {
        sum_neg = s1;
        sum_lo = t1_lo + t2_lo;
        sum_hi = t1_hi + t2_hi + (sum_lo < t1_lo ? 1ULL : 0ULL);
    } else {
        int t1_ge = (t1_hi > t2_hi) || (t1_hi == t2_hi && t1_lo >= t2_lo);
        if (t1_ge) {
            sum_neg = s1;
            sum_lo = t1_lo - t2_lo;
            sum_hi = t1_hi - t2_hi - (t1_lo < t2_lo ? 1ULL : 0ULL);
        } else {
            sum_neg = s2;
            sum_lo = t2_lo - t1_lo;
            sum_hi = t2_hi - t1_hi - (t2_lo < t1_lo ? 1ULL : 0ULL);
        }
    }

    if (sum_hi == 0 && sum_lo == 0) {
        return (dubsar_rat_t){0, 1};
    }

    uint64_t q_hi, q_lo, rem;
    dubsar_u128_divrem_u64(sum_hi, sum_lo, g, &q_hi, &q_lo, &rem);
    uint64_t g2 = dubsar_gcd_u64(rem, g);
    if (g2 > 1ULL) {
        dubsar_u128_divrem_u64(sum_hi, sum_lo, g2, &q_hi, &q_lo, &rem);
    } else {
        q_hi = sum_hi;
        q_lo = sum_lo;
    }
    if (q_hi != 0) {
        dubsar_overflow_trap(op);
    }
    uint64_t out_den;
    if (u64_mul_overflow(ud1 / g2, d1, &out_den)) {
        dubsar_overflow_trap(op);
    }
    return dubsar_rat_pack_u64(q_lo, out_den, sum_neg, op);
}
#endif

dubsar_rat_t dubsar_rat_add(dubsar_rat_t a, dubsar_rat_t b) {
    a = dubsar_rat_reduce(a);
    b = dubsar_rat_reduce(b);
#if DUBSAR_HAS_INT128
    uint64_t g = dubsar_gcd_u64((uint64_t)a.den, (uint64_t)b.den);
    dubsar_int128_t d1 = (dubsar_int128_t)((uint64_t)b.den / g);
    dubsar_int128_t d2 = (dubsar_int128_t)((uint64_t)a.den / g);
    dubsar_int128_t num = (dubsar_int128_t)a.num * d1 + (dubsar_int128_t)b.num * d2;
    dubsar_int128_t den = (dubsar_int128_t)a.den * d1;
    return dubsar_rat_pack(num, den, "addition");
#else
    return dubsar_rat_add_signed(a, b, 0, "addition");
#endif
}

dubsar_rat_t dubsar_rat_sub(dubsar_rat_t a, dubsar_rat_t b) {
    a = dubsar_rat_reduce(a);
    b = dubsar_rat_reduce(b);
#if DUBSAR_HAS_INT128
    uint64_t g = dubsar_gcd_u64((uint64_t)a.den, (uint64_t)b.den);
    dubsar_int128_t d1 = (dubsar_int128_t)((uint64_t)b.den / g);
    dubsar_int128_t d2 = (dubsar_int128_t)((uint64_t)a.den / g);
    dubsar_int128_t num = (dubsar_int128_t)a.num * d1 - (dubsar_int128_t)b.num * d2;
    dubsar_int128_t den = (dubsar_int128_t)a.den * d1;
    return dubsar_rat_pack(num, den, "subtraction");
#else
    return dubsar_rat_add_signed(a, b, 1, "subtraction");
#endif
}

dubsar_rat_t dubsar_rat_mul(dubsar_rat_t a, dubsar_rat_t b) {
    if (a.den == 0 || b.den == 0) {
        dubsar_div_zero_trap("Division by zero");
    }
#if DUBSAR_HAS_INT128
    dubsar_int128_t num = (dubsar_int128_t)a.num * (dubsar_int128_t)b.num;
    dubsar_int128_t den = (dubsar_int128_t)a.den * (dubsar_int128_t)b.den;
    return dubsar_rat_pack(num, den, "multiplication");
#else
    if (a.num == 0 || b.num == 0) {
        return (dubsar_rat_t){0, 1};
    }
    int neg = (a.num < 0) ^ (a.den < 0) ^ (b.num < 0) ^ (b.den < 0);
    uint64_t un1 = dubsar_u64_abs(a.num);
    uint64_t ud1 = dubsar_u64_abs(a.den);
    uint64_t un2 = dubsar_u64_abs(b.num);
    uint64_t ud2 = dubsar_u64_abs(b.den);
    uint64_t g1 = dubsar_gcd_u64(un1, ud2);
    uint64_t g2 = dubsar_gcd_u64(un2, ud1);
    un1 /= g1;
    ud2 /= g1;
    un2 /= g2;
    ud1 /= g2;
    uint64_t num = 0, den = 0;
    if (u64_mul_overflow(un1, un2, &num) || u64_mul_overflow(ud1, ud2, &den)) {
        dubsar_overflow_trap("multiplication");
    }
    return dubsar_rat_pack_u64(num, den, neg, "multiplication");
#endif
}

dubsar_rat_t dubsar_rat_div(dubsar_rat_t a, dubsar_rat_t b) {
    if (a.den == 0 || b.num == 0 || b.den == 0) {
        dubsar_div_zero_trap("Division by zero");
    }
#if DUBSAR_HAS_INT128
    dubsar_int128_t num = (dubsar_int128_t)a.num * (dubsar_int128_t)b.den;
    dubsar_int128_t den = (dubsar_int128_t)a.den * (dubsar_int128_t)b.num;
    return dubsar_rat_pack(num, den, "division");
#else
    if (a.num == 0) {
        return (dubsar_rat_t){0, 1};
    }
    int neg = (a.num < 0) ^ (a.den < 0) ^ (b.num < 0) ^ (b.den < 0);
    uint64_t un1 = dubsar_u64_abs(a.num);
    uint64_t ud1 = dubsar_u64_abs(a.den);
    uint64_t un2 = dubsar_u64_abs(b.den);
    uint64_t ud2 = dubsar_u64_abs(b.num);
    uint64_t g1 = dubsar_gcd_u64(un1, ud2);
    uint64_t g2 = dubsar_gcd_u64(un2, ud1);
    un1 /= g1;
    ud2 /= g1;
    un2 /= g2;
    ud1 /= g2;
    uint64_t num = 0, den = 0;
    if (u64_mul_overflow(un1, un2, &num) || u64_mul_overflow(ud1, ud2, &den)) {
        dubsar_overflow_trap("division");
    }
    return dubsar_rat_pack_u64(num, den, neg, "division");
#endif
}

dubsar_rat_t dubsar_rat_mod(dubsar_rat_t a, dubsar_rat_t b) {
    if (b.num == 0 || b.den == 0) {
        dubsar_div_zero_trap("Modulo by zero");
    }
    dubsar_rat_t div_val = dubsar_rat_div(a, b);
    int64_t floor_val = dubsar_rat_floor(div_val);
    dubsar_rat_t sub_part = dubsar_rat_mul(b, (dubsar_rat_t){floor_val, 1});
    return dubsar_rat_sub(a, sub_part);
}

dubsar_rat_t dubsar_rat_pow(dubsar_rat_t a, int64_t exp) {
    a = dubsar_rat_reduce(a);
    if (exp == 0) return (dubsar_rat_t){1, 1};
    uint64_t e = dubsar_u64_abs(exp);
    if (exp < 0) {
        if (a.num == 0) {
            fprintf(stderr, "DUB.SAR Error: Zero cannot be raised to negative power\n");
            exit(1);
        }
        int neg = a.num < 0;
        a = dubsar_rat_pack_u64((uint64_t)a.den, dubsar_u64_abs(a.num), neg, "exponentiation");
    }
    dubsar_rat_t base = a;
    dubsar_rat_t result = {1, 1};
    while (e > 0) {
        if (e & 1ULL) result = dubsar_rat_mul(result, base);
        e >>= 1;
        if (e > 0) base = dubsar_rat_mul(base, base);
    }
    return result;
}

dubsar_rat_t dubsar_rat_neg(dubsar_rat_t a) {
    a = dubsar_rat_reduce(a);
    if (a.num == INT64_MIN) {
        dubsar_overflow_trap("negation");
    }
    return (dubsar_rat_t){-a.num, a.den};
}

dubsar_rat_t dubsar_rat_abs(dubsar_rat_t a) {
    a = dubsar_rat_reduce(a);
    if (a.num == INT64_MIN) {
        dubsar_overflow_trap("absolute value");
    }
    return (dubsar_rat_t){a.num < 0 ? -a.num : a.num, a.den};
}

int64_t dubsar_rat_floor(dubsar_rat_t a) {
    a = dubsar_rat_reduce(a);
    int64_t q = a.num / a.den;
    int64_t r = a.num % a.den;
    if (a.num < 0 && r != 0) q--;
    return q;
}

int64_t dubsar_rat_ceil(dubsar_rat_t a) {
    a = dubsar_rat_reduce(a);
    int64_t q = a.num / a.den;
    int64_t r = a.num % a.den;
    if (a.num > 0 && r != 0) q++;
    return q;
}

int64_t dubsar_rat_nearest(dubsar_rat_t a) {
    a = dubsar_rat_reduce(a);
    int64_t q = a.num / a.den;
    uint64_t r = dubsar_u64_abs(a.num % a.den);
    uint64_t den = (uint64_t)a.den;
    if (r >= den - r) {
        if (a.num >= 0) q++;
        else q--;
    }
    return q;
}

int dubsar_rat_cmp(dubsar_rat_t a, dubsar_rat_t b) {
    a = dubsar_rat_reduce(a);
    b = dubsar_rat_reduce(b);
#if DUBSAR_HAS_INT128
    dubsar_int128_t lhs = (dubsar_int128_t)a.num * (dubsar_int128_t)b.den;
    dubsar_int128_t rhs = (dubsar_int128_t)b.num * (dubsar_int128_t)a.den;
    if (lhs < rhs) return -1;
    if (lhs > rhs) return 1;
    return 0;
#else
    if (a.num < 0 && b.num >= 0) return -1;
    if (a.num >= 0 && b.num < 0) return 1;
    if (a.num == 0 && b.num == 0) return 0;
    uint64_t lhs_hi, lhs_lo, rhs_hi, rhs_lo;
    dubsar_u64_mul_wide(dubsar_u64_abs(a.num), (uint64_t)b.den, &lhs_hi, &lhs_lo);
    dubsar_u64_mul_wide(dubsar_u64_abs(b.num), (uint64_t)a.den, &rhs_hi, &rhs_lo);
    int mag_cmp = 0;
    if (lhs_hi < rhs_hi || (lhs_hi == rhs_hi && lhs_lo < rhs_lo)) mag_cmp = -1;
    else if (lhs_hi > rhs_hi || (lhs_hi == rhs_hi && lhs_lo > rhs_lo)) mag_cmp = 1;
    return a.num < 0 ? -mag_cmp : mag_cmp;
#endif
}

int dubsar_rat_eq(dubsar_rat_t a, dubsar_rat_t b) { return dubsar_rat_cmp(a, b) == 0; }
int dubsar_rat_ne(dubsar_rat_t a, dubsar_rat_t b) { return dubsar_rat_cmp(a, b) != 0; }
int dubsar_rat_lt(dubsar_rat_t a, dubsar_rat_t b) { return dubsar_rat_cmp(a, b) < 0; }
int dubsar_rat_le(dubsar_rat_t a, dubsar_rat_t b) { return dubsar_rat_cmp(a, b) <= 0; }
int dubsar_rat_gt(dubsar_rat_t a, dubsar_rat_t b) { return dubsar_rat_cmp(a, b) > 0; }
int dubsar_rat_ge(dubsar_rat_t a, dubsar_rat_t b) { return dubsar_rat_cmp(a, b) >= 0; }

int dubsar_rat_is_regular(dubsar_rat_t a) {
    int64_t d = a.den;
    while (d % 2 == 0) d /= 2;
    while (d % 3 == 0) d /= 3;
    while (d % 5 == 0) d /= 5;
    return (d == 1);
}

dubsar_rat_t dubsar_rat_square(dubsar_rat_t a) {
    return dubsar_rat_mul(a, a);
}

static int64_t isqrt64(int64_t n) {
    if (n <= 0) return 0;
    uint64_t x = (uint64_t)n;
    uint64_t lo = 0;
    uint64_t hi = 3037000499ULL; /* floor(sqrt(INT64_MAX)) */
    if (x < hi) hi = x;
    while (lo < hi) {
        uint64_t mid = lo + (hi - lo + 1) / 2;
        if (mid <= x / mid) lo = mid;
        else hi = mid - 1;
    }
    return (int64_t)lo;
}

/* True when root*root equals value. A product that does not fit in int64_t cannot equal value. */
static int i64_square_equals(int64_t root, int64_t value) {
    if (root < 0) return 0;
    if (root > 0 && root > INT64_MAX / root) return 0;
    return root * root == value;
}

int dubsar_rat_is_square(dubsar_rat_t a, dubsar_rat_t *out) {
    if (a.num < 0) return 0;
    if (a.num == 0) {
        if (out) *out = (dubsar_rat_t){0, 1};
        return 1;
    }
    int64_t sn = isqrt64(a.num);
    int64_t sd = isqrt64(a.den);
    if (i64_square_equals(sn, a.num) && i64_square_equals(sd, a.den)) {
        if (out) *out = (dubsar_rat_t){sn, sd};
        return 1;
    }
    return 0;
}

dubsar_rat_t dubsar_rat_sqrt_exact(dubsar_rat_t a) {
    dubsar_rat_t out;
    if (!dubsar_rat_is_square(a, &out)) {
        fprintf(stderr, "DUB.SAR Error: Quantity is not an exact rational square; use approximate\n");
        exit(1);
    }
    return out;
}

dubsar_rat_t dubsar_rat_sqrt_babylonian(dubsar_rat_t a, int iterations) {
    if (a.num < 0) {
        fprintf(stderr, "DUB.SAR Error: Negative quantity has no real square root\n");
        exit(1);
    }
    if (a.num == 0) return (dubsar_rat_t){0, 1};
    dubsar_rat_t exact;
    if (dubsar_rat_is_square(a, &exact)) return exact;

    int64_t sn = isqrt64(a.num);
    int64_t sd = isqrt64(a.den);
    if (sn == 0) sn = 1;
    if (sd == 0) sd = 1;
    dubsar_rat_t x = dubsar_rat_make(sn, sd);
    dubsar_rat_t half = {1, 2};

    for (int i = 0; i < iterations; ++i) {
        dubsar_rat_t div = dubsar_rat_div(a, x);
        dubsar_rat_t sum = dubsar_rat_add(x, div);
        x = dubsar_rat_mul(sum, half);
    }
    return x;
}

void dubsar_format_sexagesimal(dubsar_rat_t r, char *buf, size_t max_len) {
    r = dubsar_rat_reduce(r);
    if (r.den == 1) {
        snprintf(buf, max_len, "%lld", (long long)r.num);
        return;
    }
    const char *sign = r.num < 0 ? "-" : "";
    uint64_t abs_num = dubsar_u64_abs(r.num);
    uint64_t ud = (uint64_t)r.den;
    uint64_t whole = abs_num / ud;
    uint64_t rem = abs_num % ud;

    char digits[256];
    digits[0] = '\0';
    int count = 0;
    int first = 1;
    while (rem > 0 && count < 10) {
        uint64_t digit = 0;
        dubsar_u64_mul60_divmod(rem, ud, &digit, &rem);
        char part[32];
        if (first) {
            snprintf(part, sizeof(part), "%llu", (unsigned long long)digit);
            first = 0;
        } else {
            snprintf(part, sizeof(part), ",%llu", (unsigned long long)digit);
        }
        strncat(digits, part, sizeof(digits) - strlen(digits) - 1);
        count++;
    }
    if (first) {
        strncpy(digits, "0", sizeof(digits) - 1);
    }
    snprintf(buf, max_len, "%s%llu;%s", sign, (unsigned long long)whole, digits);
}

void dubsar_format_canonical_rat(dubsar_rat_t r, char *buf, size_t max_len) {
    r = dubsar_rat_reduce(r);
    if (r.den == 1) {
        snprintf(buf, max_len, "%lld", (long long)r.num);
        return;
    }
    if (dubsar_rat_is_regular(r)) {
        dubsar_format_sexagesimal(r, buf, max_len);
        return;
    }
    uint64_t abs_num = dubsar_u64_abs(r.num);
    uint64_t ud = (uint64_t)r.den;
    if (abs_num >= ud) {
        uint64_t whole = abs_num / ud;
        uint64_t rem = abs_num % ud;
        if (rem == 0) {
            snprintf(buf, max_len, "%s%llu", r.num < 0 ? "-" : "", (unsigned long long)whole);
            return;
        }
        if (r.num < 0) {
            snprintf(buf, max_len, "-(%llu + %llu/%llu)",
                     (unsigned long long)whole, (unsigned long long)rem, (unsigned long long)ud);
        } else {
            snprintf(buf, max_len, "%llu + %llu/%llu",
                     (unsigned long long)whole, (unsigned long long)rem, (unsigned long long)ud);
        }
        return;
    }
    snprintf(buf, max_len, "%lld/%lld", (long long)r.num, (long long)r.den);
}

/* ==============================================================================
 * 2. Dimensioned Quantities
 * ============================================================================== */

dubsar_quant_t dubsar_quant_make(dubsar_rat_t val, const char *unit) {
    dubsar_quant_t q;
    q.val = val;
    q.unit = unit;
    return q;
}

void dubsar_quant_format(dubsar_quant_t q, char *buf, size_t max_len) {
    char rat_buf[128];
    dubsar_format_canonical_rat(q.val, rat_buf, sizeof(rat_buf));
    if (q.unit && q.unit[0] != '\0') {
        snprintf(buf, max_len, "%s %s", rat_buf, q.unit);
    } else {
        snprintf(buf, max_len, "%s", rat_buf);
    }
}

/* ==============================================================================
 * 3. Geometric Mathematics: Triangles, Inclinations, Turns, Directions
 * ============================================================================== */

dubsar_triangle_t dubsar_triangle_determine(dubsar_rat_t w, dubsar_rat_t l, dubsar_rat_t d,
                                            int has_w, int has_l, int has_d) {
    dubsar_triangle_t tri = {w, l, d, 0};
    if (has_w && has_l && !has_d) {
        dubsar_rat_t sum = dubsar_rat_add(dubsar_rat_square(w), dubsar_rat_square(l));
        tri.diagonal = dubsar_rat_sqrt_exact(sum);
        tri.is_valid = 1;
    } else if (has_w && has_d && !has_l) {
        dubsar_rat_t diff = dubsar_rat_sub(dubsar_rat_square(d), dubsar_rat_square(w));
        if (diff.num < 0) {
            fprintf(stderr, "DUB.SAR Error: Diagonal must be strictly greater than the known side\n");
            exit(1);
        }
        tri.length = dubsar_rat_sqrt_exact(diff);
        tri.is_valid = 1;
    } else if (has_l && has_d && !has_w) {
        dubsar_rat_t diff = dubsar_rat_sub(dubsar_rat_square(d), dubsar_rat_square(l));
        if (diff.num < 0) {
            fprintf(stderr, "DUB.SAR Error: Diagonal must be strictly greater than the known side\n");
            exit(1);
        }
        tri.width = dubsar_rat_sqrt_exact(diff);
        tri.is_valid = 1;
    } else if (has_w && has_l && has_d) {
        tri.is_valid = dubsar_triangle_validate(w, l, d);
    }
    return tri;
}

int dubsar_triangle_validate(dubsar_rat_t w, dubsar_rat_t l, dubsar_rat_t d) {
    dubsar_rat_t lhs = dubsar_rat_add(dubsar_rat_square(w), dubsar_rat_square(l));
    dubsar_rat_t rhs = dubsar_rat_square(d);
    return dubsar_rat_eq(lhs, rhs);
}

dubsar_inclination_t dubsar_make_inclination(dubsar_rat_t rise, dubsar_rat_t run) {
    dubsar_inclination_t inc;
    inc.rise = rise;
    inc.run = run;
    inc.inclination = dubsar_rat_div(rise, run);
    inc.feed = dubsar_rat_div(run, rise);
    return inc;
}

dubsar_turn_t dubsar_turn_make(int64_t num, int64_t den) {
    dubsar_rat_t r = dubsar_rat_make(num, den);
    // Wrap modulo 1: frac = r - floor(r)
    int64_t fl = dubsar_rat_floor(r);
    r = dubsar_rat_sub(r, (dubsar_rat_t){fl, 1});
    dubsar_turn_t t = {r};
    return t;
}

dubsar_turn_t dubsar_turn_add(dubsar_turn_t a, dubsar_turn_t b) {
    dubsar_rat_t sum = dubsar_rat_add(a.fraction, b.fraction);
    int64_t fl = dubsar_rat_floor(sum);
    return (dubsar_turn_t){dubsar_rat_sub(sum, (dubsar_rat_t){fl, 1})};
}

dubsar_turn_t dubsar_turn_sub(dubsar_turn_t a, dubsar_turn_t b) {
    dubsar_rat_t diff = dubsar_rat_sub(a.fraction, b.fraction);
    int64_t fl = dubsar_rat_floor(diff);
    return (dubsar_turn_t){dubsar_rat_sub(diff, (dubsar_rat_t){fl, 1})};
}

dubsar_direction_t dubsar_direction_from_run_rise(dubsar_rat_t run, dubsar_rat_t rise) {
    dubsar_direction_t dir;
    dir.dx = run;
    dir.dy = rise;
    dir.has_turn = 0;
    // Special exact cases
    if (rise.num == 0 && run.num > 0) {
        dir.turn = (dubsar_turn_t){{0, 1}};
        dir.has_turn = 1;
    } else if (run.num == 0 && rise.num > 0) {
        dir.turn = (dubsar_turn_t){{1, 4}};
        dir.has_turn = 1;
    } else if (rise.num == 0 && run.num < 0) {
        dir.turn = (dubsar_turn_t){{1, 2}};
        dir.has_turn = 1;
    } else if (run.num == 0 && rise.num < 0) {
        dir.turn = (dubsar_turn_t){{3, 4}};
        dir.has_turn = 1;
    } else if (dubsar_rat_eq(run, rise) && run.num > 0) {
        dir.turn = (dubsar_turn_t){{1, 8}};
        dir.has_turn = 1;
    }
    return dir;
}

dubsar_direction_t dubsar_direction_from_turn(dubsar_turn_t t) {
    dubsar_direction_t dir;
    dir.turn = t;
    dir.has_turn = 1;
    // Map canonical turns to exact orthogonal components
    dubsar_rat_t f = t.fraction;
    if (f.num == 0) {
        dir.dx = (dubsar_rat_t){1, 1};
        dir.dy = (dubsar_rat_t){0, 1};
    } else if (f.num == 1 && f.den == 4) {
        dir.dx = (dubsar_rat_t){0, 1};
        dir.dy = (dubsar_rat_t){1, 1};
    } else if (f.num == 1 && f.den == 2) {
        dir.dx = (dubsar_rat_t){-1, 1};
        dir.dy = (dubsar_rat_t){0, 1};
    } else if (f.num == 3 && f.den == 4) {
        dir.dx = (dubsar_rat_t){0, 1};
        dir.dy = (dubsar_rat_t){-1, 1};
    } else if (f.num == 1 && f.den == 8) {
        dir.dx = (dubsar_rat_t){17, 24};
        dir.dy = (dubsar_rat_t){17, 24};
    } else if (f.num == 3 && f.den == 8) {
        dir.dx = (dubsar_rat_t){-17, 24};
        dir.dy = (dubsar_rat_t){17, 24};
    } else if (f.num == 5 && f.den == 8) {
        dir.dx = (dubsar_rat_t){-17, 24};
        dir.dy = (dubsar_rat_t){-17, 24};
    } else if (f.num == 7 && f.den == 8) {
        dir.dx = (dubsar_rat_t){17, 24};
        dir.dy = (dubsar_rat_t){-17, 24};
    } else {
        fprintf(stderr,
            "DUB.SAR Error: Direction with turn %lld/%lld has no exact rational components. Use approximate.\n",
            (long long)f.num, (long long)f.den);
        exit(1);
    }
    return dir;
}

dubsar_directed_t dubsar_directed_make(dubsar_rat_t mag, const char *unit, dubsar_direction_t dir) {
    dubsar_directed_t d;
    d.magnitude = mag;
    d.unit = unit;
    d.direction = dir;
    return d;
}

dubsar_direction_t dubsar_direction_rotate(dubsar_direction_t d, dubsar_turn_t t) {
    if (!d.has_turn) {
        dubsar_direction_t twist = dubsar_direction_from_turn(t);
        dubsar_rat_t new_run = dubsar_rat_sub(dubsar_rat_mul(d.dx, twist.dx), dubsar_rat_mul(d.dy, twist.dy));
        dubsar_rat_t new_rise = dubsar_rat_add(dubsar_rat_mul(d.dx, twist.dy), dubsar_rat_mul(d.dy, twist.dx));
        return dubsar_direction_from_run_rise(new_run, new_rise);
    }
    return dubsar_direction_from_turn(dubsar_turn_add(d.turn, t));
}

dubsar_directed_t dubsar_directed_rotate(dubsar_directed_t q, dubsar_turn_t t) {
    return dubsar_directed_make(q.magnitude, q.unit, dubsar_direction_rotate(q.direction, t));
}

dubsar_directed_t dubsar_directed_add(dubsar_directed_t a, dubsar_directed_t b) {
    dubsar_direction_t da = a.direction.has_turn ? dubsar_direction_from_turn(a.direction.turn) : a.direction;
    dubsar_direction_t db = b.direction.has_turn ? dubsar_direction_from_turn(b.direction.turn) : b.direction;

    dubsar_rat_t x1 = dubsar_rat_mul(a.magnitude, da.dx);
    dubsar_rat_t y1 = dubsar_rat_mul(a.magnitude, da.dy);
    dubsar_rat_t x2 = dubsar_rat_mul(b.magnitude, db.dx);
    dubsar_rat_t y2 = dubsar_rat_mul(b.magnitude, db.dy);

    dubsar_rat_t x = dubsar_rat_add(x1, x2);
    dubsar_rat_t y = dubsar_rat_add(y1, y2);

    dubsar_rat_t mag_sq = dubsar_rat_add(dubsar_rat_square(x), dubsar_rat_square(y));
    dubsar_rat_t mag;
    if (!dubsar_rat_is_square(mag_sq, &mag)) {
        mag = dubsar_rat_sqrt_babylonian(mag_sq, 4);
    }
    dubsar_direction_t dir = dubsar_direction_from_run_rise(x, y);
    return dubsar_directed_make(mag, a.unit, dir);
}

/* ==============================================================================
 * 4. General Tagged Value System
 * ============================================================================== */

dubsar_val_t dubsar_val_empty(void) {
    dubsar_val_t v;
    memset(&v, 0, sizeof(v));
    v.kind = DUBSAR_VAL_EMPTY;
    v.as.rat = (dubsar_rat_t){0, 1};
    return v;
}

dubsar_val_t dubsar_val_rat(dubsar_rat_t r) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_RAT;
    v.as.rat = r;
    return v;
}

dubsar_val_t dubsar_val_quant(dubsar_rat_t r, const char *unit) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_QUANT;
    v.as.quant = dubsar_quant_make(r, unit);
    return v;
}

dubsar_val_t dubsar_val_bool(int b) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_BOOL;
    v.as.boolean = b ? 1 : 0;
    return v;
}

dubsar_val_t dubsar_val_str(const char *s) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_STR;
    v.as.str = s;
    return v;
}

dubsar_val_t dubsar_val_triangle(dubsar_triangle_t t) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_TRIANGLE;
    v.as.triangle = t;
    return v;
}

dubsar_val_t dubsar_val_inclination(dubsar_inclination_t inc) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_INCLINATION;
    v.as.inclination = inc;
    return v;
}

dubsar_val_t dubsar_val_turn(dubsar_turn_t t) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_TURN;
    v.as.turn = t;
    return v;
}

dubsar_val_t dubsar_val_direction(dubsar_direction_t d) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_DIRECTION;
    v.as.direction = d;
    return v;
}

dubsar_val_t dubsar_val_directed(dubsar_directed_t d) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_DIRECTED;
    v.as.directed = d;
    return v;
}

dubsar_val_t dubsar_val_tablet(dubsar_tablet_t *t) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_TABLET;
    v.as.tablet = t;
    return v;
}

dubsar_rat_t dubsar_val_to_rat(dubsar_val_t v) {
    if (v.kind == DUBSAR_VAL_QUANT) return v.as.quant.val;
    if (v.kind == DUBSAR_VAL_RAT) return v.as.rat;
    return (dubsar_rat_t){0, 1};
}

dubsar_val_t dubsar_val_rotate(dubsar_val_t target, dubsar_turn_t t) {
    if (target.kind == DUBSAR_VAL_TURN) {
        return dubsar_val_turn(dubsar_turn_add(target.as.turn, t));
    }
    if (target.kind == DUBSAR_VAL_DIRECTION) {
        return dubsar_val_direction(dubsar_direction_rotate(target.as.direction, t));
    }
    if (target.kind == DUBSAR_VAL_DIRECTED) {
        return dubsar_val_directed(dubsar_directed_rotate(target.as.directed, t));
    }
    if (target.kind == DUBSAR_VAL_QUANT) {
        dubsar_direction_t base_dir = dubsar_direction_from_turn((dubsar_turn_t){{0, 1}});
        dubsar_directed_t dq = dubsar_directed_make(target.as.quant.val, target.as.quant.unit, base_dir);
        return dubsar_val_directed(dubsar_directed_rotate(dq, t));
    }
    if (target.kind == DUBSAR_VAL_RAT) {
        dubsar_direction_t base_dir = dubsar_direction_from_turn((dubsar_turn_t){{0, 1}});
        dubsar_directed_t dq = dubsar_directed_make(target.as.rat, NULL, base_dir);
        return dubsar_val_directed(dubsar_directed_rotate(dq, t));
    }
    return target;
}

dubsar_val_t dubsar_val_get_field(dubsar_val_t val, const char *field) {
    if (val.kind == DUBSAR_VAL_EMPTY) return dubsar_val_empty();
    if (val.kind == DUBSAR_VAL_TRIANGLE) {
        if (!strcmp(field, "width") || !strcmp(field, "short_side")) return dubsar_val_rat(val.as.triangle.width);
        if (!strcmp(field, "length") || !strcmp(field, "long_side")) return dubsar_val_rat(val.as.triangle.length);
        if (!strcmp(field, "diagonal") || !strcmp(field, "hypotenuse")) return dubsar_val_rat(val.as.triangle.diagonal);
        if (!strcmp(field, "is_valid") || !strcmp(field, "valid")) return dubsar_val_bool(val.as.triangle.is_valid);
        if (!strcmp(field, "inclination")) {
            dubsar_rat_t inc = dubsar_rat_div(val.as.triangle.length, val.as.triangle.width);
            return dubsar_val_rat(inc);
        }
        if (!strcmp(field, "feed")) {
            dubsar_rat_t fd = dubsar_rat_div(val.as.triangle.width, val.as.triangle.length);
            return dubsar_val_rat(fd);
        }
        if (!strcmp(field, "area")) {
            dubsar_rat_t pr = dubsar_rat_mul(val.as.triangle.width, val.as.triangle.length);
            return dubsar_val_rat(dubsar_rat_mul(pr, (dubsar_rat_t){1, 2}));
        }
    } else if (val.kind == DUBSAR_VAL_INCLINATION) {
        if (!strcmp(field, "rise")) return dubsar_val_rat(val.as.inclination.rise);
        if (!strcmp(field, "run")) return dubsar_val_rat(val.as.inclination.run);
        if (!strcmp(field, "inclination")) return dubsar_val_rat(val.as.inclination.inclination);
        if (!strcmp(field, "feed")) return dubsar_val_rat(val.as.inclination.feed);
    } else if (val.kind == DUBSAR_VAL_DIRECTED) {
        if (!strcmp(field, "magnitude")) return dubsar_val_quant(val.as.directed.magnitude, val.as.directed.unit);
        if (!strcmp(field, "direction")) return dubsar_val_direction(val.as.directed.direction);
    } else if (val.kind == DUBSAR_VAL_DIRECTION) {
        if (!strcmp(field, "turn")) return dubsar_val_turn(val.as.direction.turn);
        if (!strcmp(field, "dx") || !strcmp(field, "horizontal")) return dubsar_val_rat(val.as.direction.dx);
        if (!strcmp(field, "dy") || !strcmp(field, "vertical")) return dubsar_val_rat(val.as.direction.dy);
    } else if (val.kind == DUBSAR_VAL_DETERMINATION) {
        for (size_t i = 0; i < val.as.det.count; ++i) {
            if (!strcmp(val.as.det.fields[i].name, field)) {
                return *val.as.det.fields[i].val;
            }
        }
    }
    return dubsar_val_empty();
}

void dubsar_format_val(dubsar_val_t val, char *buf, size_t max_len) {
    switch (val.kind) {
        case DUBSAR_VAL_EMPTY:
            snprintf(buf, max_len, "empty");
            break;
        case DUBSAR_VAL_RAT:
            dubsar_format_canonical_rat(val.as.rat, buf, max_len);
            break;
        case DUBSAR_VAL_QUANT:
            dubsar_quant_format(val.as.quant, buf, max_len);
            break;
        case DUBSAR_VAL_BOOL:
            snprintf(buf, max_len, "%s", val.as.boolean ? "1" : "0");
            break;
        case DUBSAR_VAL_STR:
            snprintf(buf, max_len, "%s", val.as.str ? val.as.str : "");
            break;
        case DUBSAR_VAL_TRIANGLE: {
            char w_str[64], l_str[64], d_str[64];
            dubsar_format_canonical_rat(val.as.triangle.width, w_str, sizeof(w_str));
            dubsar_format_canonical_rat(val.as.triangle.length, l_str, sizeof(l_str));
            dubsar_format_canonical_rat(val.as.triangle.diagonal, d_str, sizeof(d_str));
            snprintf(buf, max_len, "right_triangle(width: %s, length: %s, diagonal: %s)", w_str, l_str, d_str);
            break;
        }
        case DUBSAR_VAL_INCLINATION: {
            char inc_str[64], fd_str[64];
            dubsar_format_canonical_rat(val.as.inclination.inclination, inc_str, sizeof(inc_str));
            dubsar_format_canonical_rat(val.as.inclination.feed, fd_str, sizeof(fd_str));
            snprintf(buf, max_len, "inclination(slope: %s, feed: %s)", inc_str, fd_str);
            break;
        }
        case DUBSAR_VAL_TURN: {
            char frac_str[64];
            dubsar_format_canonical_rat(val.as.turn.fraction, frac_str, sizeof(frac_str));
            if (val.as.turn.fraction.num == 1 && val.as.turn.fraction.den == 4) {
                snprintf(buf, max_len, "quarter-turn");
            } else if (val.as.turn.fraction.num == 1 && val.as.turn.fraction.den == 2) {
                snprintf(buf, max_len, "half-turn");
            } else {
                snprintf(buf, max_len, "%s-turn", frac_str);
            }
            break;
        }
        case DUBSAR_VAL_DIRECTION: {
            if (val.as.direction.has_turn) {
                char turn_buf[64];
                dubsar_val_t tv = dubsar_val_turn(val.as.direction.turn);
                dubsar_format_val(tv, turn_buf, sizeof(turn_buf));
                snprintf(buf, max_len, "direction(%s)", turn_buf);
            } else {
                char x_buf[64], y_buf[64];
                dubsar_format_canonical_rat(val.as.direction.dx, x_buf, sizeof(x_buf));
                dubsar_format_canonical_rat(val.as.direction.dy, y_buf, sizeof(y_buf));
                snprintf(buf, max_len, "direction(run: %s, rise: %s)", x_buf, y_buf);
            }
            break;
        }
        case DUBSAR_VAL_DIRECTED: {
            char mag_buf[64], dir_buf[128];
            dubsar_quant_t q = dubsar_quant_make(val.as.directed.magnitude, val.as.directed.unit);
            dubsar_quant_format(q, mag_buf, sizeof(mag_buf));
            dubsar_val_t dv = dubsar_val_direction(val.as.directed.direction);
            dubsar_format_val(dv, dir_buf, sizeof(dir_buf));
            snprintf(buf, max_len, "%s along %s", mag_buf, dir_buf);
            break;
        }
        case DUBSAR_VAL_TABLET: {
            snprintf(buf, max_len, "tablet \"%s\"", val.as.tablet ? val.as.tablet->name : "");
            break;
        }
        case DUBSAR_VAL_DETERMINATION: {
            snprintf(buf, max_len, "determination");
            break;
        }
        case DUBSAR_VAL_APPROX: {
            char inner[256];
            if (val.as.approx.unit && val.as.approx.unit[0] != '\0') {
                dubsar_quant_t q = dubsar_quant_make(val.as.approx.val, val.as.approx.unit);
                dubsar_quant_format(q, inner, sizeof(inner));
            } else {
                dubsar_format_canonical_rat(val.as.approx.val, inner, sizeof(inner));
            }
            snprintf(buf, max_len, "~%s", inner);
            break;
        }
    }
}

void dubsar_print_val(dubsar_val_t val) {
    if (val.kind == DUBSAR_VAL_DETERMINATION) {
        for (size_t i = 0; i < val.as.det.count; ++i) {
            dubsar_print_val(*val.as.det.fields[i].val);
        }
        return;
    }
    char buf[512];
    dubsar_format_val(val, buf, sizeof(buf));
    printf("%s\n", buf);
}

dubsar_val_t dubsar_val_add(dubsar_val_t a, dubsar_val_t b) {
    if (a.kind == DUBSAR_VAL_DIRECTED && b.kind == DUBSAR_VAL_DIRECTED) {
        return dubsar_val_directed(dubsar_directed_add(a.as.directed, b.as.directed));
    }
    const char *unit = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.unit : ((b.kind == DUBSAR_VAL_QUANT) ? b.as.quant.unit : NULL);
    dubsar_rat_t ra = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.val : a.as.rat;
    dubsar_rat_t rb = (b.kind == DUBSAR_VAL_QUANT) ? b.as.quant.val : b.as.rat;
    dubsar_rat_t res = dubsar_rat_add(ra, rb);
    return unit ? dubsar_val_quant(res, unit) : dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_sub(dubsar_val_t a, dubsar_val_t b) {
    const char *unit = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.unit : ((b.kind == DUBSAR_VAL_QUANT) ? b.as.quant.unit : NULL);
    dubsar_rat_t ra = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.val : a.as.rat;
    dubsar_rat_t rb = (b.kind == DUBSAR_VAL_QUANT) ? b.as.quant.val : b.as.rat;
    dubsar_rat_t res = dubsar_rat_sub(ra, rb);
    return unit ? dubsar_val_quant(res, unit) : dubsar_val_rat(res);
}

static const char *dubsar_unit_mul_names(const char *a, const char *b);

dubsar_val_t dubsar_val_mul(dubsar_val_t a, dubsar_val_t b) {
    if (a.kind == DUBSAR_VAL_DIRECTED && (b.kind == DUBSAR_VAL_RAT || b.kind == DUBSAR_VAL_QUANT)) {
        dubsar_rat_t factor = dubsar_val_to_rat(b);
        dubsar_directed_t d = a.as.directed;
        d.magnitude = dubsar_rat_mul(d.magnitude, factor);
        return dubsar_val_directed(d);
    }
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    dubsar_rat_t rb = dubsar_val_to_rat(b);
    dubsar_rat_t res = dubsar_rat_mul(ra, rb);
    if (a.kind == DUBSAR_VAL_QUANT && b.kind == DUBSAR_VAL_QUANT) {
        return dubsar_val_quant(res, dubsar_unit_mul_names(a.as.quant.unit, b.as.quant.unit));
    }
    const char *unit = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.unit : ((b.kind == DUBSAR_VAL_QUANT) ? b.as.quant.unit : NULL);
    return unit ? dubsar_val_quant(res, unit) : dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_div(dubsar_val_t a, dubsar_val_t b) {
    const char *unit = (a.kind == DUBSAR_VAL_QUANT && b.kind != DUBSAR_VAL_QUANT) ? a.as.quant.unit : NULL;
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    dubsar_rat_t rb = dubsar_val_to_rat(b);
    dubsar_rat_t res = dubsar_rat_div(ra, rb);
    return unit ? dubsar_val_quant(res, unit) : dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_mod(dubsar_val_t a, dubsar_val_t b) {
    const char *unit = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.unit : NULL;
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    dubsar_rat_t rb = dubsar_val_to_rat(b);
    dubsar_rat_t res = dubsar_rat_mod(ra, rb);
    return unit ? dubsar_val_quant(res, unit) : dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_pow(dubsar_val_t a, dubsar_val_t b) {
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    dubsar_rat_t rb = dubsar_rat_reduce(dubsar_val_to_rat(b));
    if (rb.den != 1) {
        fprintf(stderr, "DUB.SAR Error: Power exponent must be an integer\n");
        exit(1);
    }
    dubsar_rat_t res = dubsar_rat_pow(ra, rb.num);
    return dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_neg(dubsar_val_t a) {
    if (a.kind == DUBSAR_VAL_QUANT) {
        return dubsar_val_quant(dubsar_rat_neg(a.as.quant.val), a.as.quant.unit);
    }
    return dubsar_val_rat(dubsar_rat_neg(dubsar_val_to_rat(a)));
}

dubsar_val_t dubsar_val_abs(dubsar_val_t a) {
    if (a.kind == DUBSAR_VAL_QUANT) {
        return dubsar_val_quant(dubsar_rat_abs(a.as.quant.val), a.as.quant.unit);
    }
    return dubsar_val_rat(dubsar_rat_abs(dubsar_val_to_rat(a)));
}

dubsar_val_t dubsar_val_floor(dubsar_val_t a) {
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    int64_t fl = dubsar_rat_floor(ra);
    dubsar_rat_t res = {fl, 1};
    if (a.kind == DUBSAR_VAL_QUANT) return dubsar_val_quant(res, a.as.quant.unit);
    return dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_ceil(dubsar_val_t a) {
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    int64_t cl = dubsar_rat_ceil(ra);
    dubsar_rat_t res = {cl, 1};
    if (a.kind == DUBSAR_VAL_QUANT) return dubsar_val_quant(res, a.as.quant.unit);
    return dubsar_val_rat(res);
}

dubsar_val_t dubsar_val_nearest(dubsar_val_t a) {
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    int64_t nr = dubsar_rat_nearest(ra);
    dubsar_rat_t res = {nr, 1};
    if (a.kind == DUBSAR_VAL_QUANT) return dubsar_val_quant(res, a.as.quant.unit);
    return dubsar_val_rat(res);
}

static void dubsar_unit_split(const char *unit, char *base, size_t base_cap, int *exp) {
    base[0] = '\0';
    *exp = 0;
    if (!unit || unit[0] == '\0' || base_cap == 0) return;
    const char *hat = strrchr(unit, '^');
    if (hat && hat > unit) {
        const char *p = hat + 1;
        int sign = 1;
        if (*p == '-') { sign = -1; p++; }
        if (*p && strspn(p, "0123456789") == strlen(p)) {
            size_t n = (size_t)(hat - unit);
            if (n >= base_cap) n = base_cap - 1;
            memcpy(base, unit, n);
            base[n] = '\0';
            *exp = sign * atoi(p);
            return;
        }
    }
    strncpy(base, unit, base_cap - 1);
    base[base_cap - 1] = '\0';
    *exp = 1;
}

static const char *dubsar_unit_join(const char *base, int exp) {
    char buf[160];
    if (!base || base[0] == '\0' || exp == 0) return NULL;
    if (exp == 1) snprintf(buf, sizeof(buf), "%s", base);
    else snprintf(buf, sizeof(buf), "%s^%d", base, exp);
    char *out = (char *)malloc(strlen(buf) + 1);
    if (!out) {
        fprintf(stderr, "DUB.SAR Error: out of memory\n");
        exit(1);
    }
    memcpy(out, buf, strlen(buf) + 1);
    return out;
}

static const char *dubsar_unit_mul_names(const char *a, const char *b) {
    char left[96], right[96];
    int ea = 0, eb = 0;
    dubsar_unit_split(a, left, sizeof(left), &ea);
    dubsar_unit_split(b, right, sizeof(right), &eb);
    if (ea == 0) return dubsar_unit_join(right, eb);
    if (eb == 0) return dubsar_unit_join(left, ea);
    if (strcmp(left, right) == 0) return dubsar_unit_join(left, ea + eb);
    char buf[220];
    snprintf(buf, sizeof(buf), "%s * %s", a ? a : "", b ? b : "");
    char *out = (char *)malloc(strlen(buf) + 1);
    if (!out) {
        fprintf(stderr, "DUB.SAR Error: out of memory\n");
        exit(1);
    }
    memcpy(out, buf, strlen(buf) + 1);
    return out;
}

static const char *dubsar_unit_sqrt_name(const char *unit) {
    char base[96];
    int exp = 0;
    dubsar_unit_split(unit, base, sizeof(base), &exp);
    if (exp == 0) return NULL;
    if (exp % 2 != 0) {
        fprintf(stderr, "DUB.SAR Error: Cannot take square root of unit %s with odd dimension exponent\n", unit);
        exit(1);
    }
    return dubsar_unit_join(base, exp / 2);
}

dubsar_val_t dubsar_val_square(dubsar_val_t a) {
    dubsar_rat_t squared = dubsar_rat_square(dubsar_val_to_rat(a));
    if (a.kind == DUBSAR_VAL_QUANT && a.as.quant.unit && a.as.quant.unit[0] != '\0') {
        return dubsar_val_quant(squared, dubsar_unit_mul_names(a.as.quant.unit, a.as.quant.unit));
    }
    return dubsar_val_rat(squared);
}

dubsar_val_t dubsar_val_sqrt_exact(dubsar_val_t a) {
    dubsar_rat_t root = dubsar_rat_sqrt_exact(dubsar_val_to_rat(a));
    if (a.kind == DUBSAR_VAL_QUANT && a.as.quant.unit && a.as.quant.unit[0] != '\0') {
        const char *rooted = dubsar_unit_sqrt_name(a.as.quant.unit);
        if (!rooted) return dubsar_val_rat(root);
        return dubsar_val_quant(root, rooted);
    }
    return dubsar_val_rat(root);
}

dubsar_val_t dubsar_val_approximate(dubsar_val_t a) {
    dubsar_val_t v;
    memset(&v, 0, sizeof(v));
    v.kind = DUBSAR_VAL_APPROX;
    v.as.approx.val = dubsar_val_to_rat(a);
    v.as.approx.unit = (a.kind == DUBSAR_VAL_QUANT) ? a.as.quant.unit : NULL;
    v.as.approx.precision = 6;
    return v;
}

dubsar_val_t dubsar_val_cmp_op(dubsar_val_t a, dubsar_val_t b, const char *op) {
    if (a.kind == DUBSAR_VAL_APPROX || b.kind == DUBSAR_VAL_APPROX) {
        fprintf(stderr, "DUB.SAR Error: Approximate values cannot participate in exact comparison\n");
        exit(1);
    }
    int res = 0;
    if (a.kind == DUBSAR_VAL_EMPTY || b.kind == DUBSAR_VAL_EMPTY) {
        if (!strcmp(op, "<") || !strcmp(op, "lesser")) {
            res = (b.kind == DUBSAR_VAL_EMPTY && a.kind != DUBSAR_VAL_EMPTY);
        } else if (!strcmp(op, "<=")) {
            res = (b.kind == DUBSAR_VAL_EMPTY);
        } else if (!strcmp(op, ">") || !strcmp(op, "greater")) {
            res = (a.kind == DUBSAR_VAL_EMPTY && b.kind != DUBSAR_VAL_EMPTY);
        } else if (!strcmp(op, ">=")) {
            res = (a.kind == DUBSAR_VAL_EMPTY);
        } else if (!strcmp(op, "==")) {
            res = (a.kind == DUBSAR_VAL_EMPTY && b.kind == DUBSAR_VAL_EMPTY);
        } else if (!strcmp(op, "!=")) {
            res = !(a.kind == DUBSAR_VAL_EMPTY && b.kind == DUBSAR_VAL_EMPTY);
        }
        return dubsar_val_bool(res);
    }
    dubsar_rat_t ra = dubsar_val_to_rat(a);
    dubsar_rat_t rb = dubsar_val_to_rat(b);
    int cmp = dubsar_rat_cmp(ra, rb);
    if (!strcmp(op, "<") || !strcmp(op, "lesser")) res = cmp < 0;
    else if (!strcmp(op, "<=")) res = cmp <= 0;
    else if (!strcmp(op, ">") || !strcmp(op, "greater")) res = cmp > 0;
    else if (!strcmp(op, ">=")) res = cmp >= 0;
    else if (!strcmp(op, "==")) res = cmp == 0;
    else if (!strcmp(op, "!=")) res = cmp != 0;
    return dubsar_val_bool(res);
}

int dubsar_val_is_truthy(dubsar_val_t v) {
    if (v.kind == DUBSAR_VAL_EMPTY) return 0;
    if (v.kind == DUBSAR_VAL_BOOL) return v.as.boolean != 0;
    if (v.kind == DUBSAR_VAL_RAT) return v.as.rat.num != 0;
    if (v.kind == DUBSAR_VAL_QUANT) return v.as.quant.val.num != 0;
    return 1;
}

dubsar_val_t dubsar_val_make_determination(const char *name, size_t count, const char **field_names, dubsar_val_t **field_ptrs) {
    dubsar_val_t v;
    v.kind = DUBSAR_VAL_DETERMINATION;
    strncpy(v.as.det.name, name ? name : "determination", sizeof(v.as.det.name) - 1);
    v.as.det.name[sizeof(v.as.det.name) - 1] = '\0';
    v.as.det.count = count;
    v.as.det.fields = (dubsar_field_t*)malloc(sizeof(dubsar_field_t) * (count > 0 ? count : 1));
    for (size_t i = 0; i < count; ++i) {
        strncpy(v.as.det.fields[i].name, field_names[i], sizeof(v.as.det.fields[i].name) - 1);
        v.as.det.fields[i].name[sizeof(v.as.det.fields[i].name) - 1] = '\0';
        v.as.det.fields[i].val = field_ptrs[i];
    }
    return v;
}

dubsar_val_t dubsar_val_clone(dubsar_val_t v) {
    if (v.kind == DUBSAR_VAL_DETERMINATION) {
        dubsar_val_t copy = v;
        size_t count = v.as.det.count;
        copy.as.det.fields = (dubsar_field_t*)malloc(sizeof(dubsar_field_t) * (count > 0 ? count : 1));
        for (size_t i = 0; i < count; ++i) {
            strncpy(copy.as.det.fields[i].name, v.as.det.fields[i].name, sizeof(copy.as.det.fields[i].name) - 1);
            copy.as.det.fields[i].name[sizeof(copy.as.det.fields[i].name) - 1] = '\0';
            copy.as.det.fields[i].val = (dubsar_val_t*)malloc(sizeof(dubsar_val_t));
            *(copy.as.det.fields[i].val) = *(v.as.det.fields[i].val);
        }
        return copy;
    }
    return v;
}

/* ==============================================================================
 * 5. First-Class Tablet Data Model & Embedded Archive
 * ============================================================================== */

dubsar_tablet_t* dubsar_tablet_create_sequence(const char *name, size_t prealloc_len) {
    dubsar_tablet_t *t = (dubsar_tablet_t*)malloc(sizeof(dubsar_tablet_t));
    strncpy(t->name, name ? name : "sequence", sizeof(t->name) - 1);
    t->name[sizeof(t->name) - 1] = '\0';
    t->shape = DUBSAR_TABLET_SEQUENCE;
    t->count = 0;
    t->capacity = prealloc_len > 4 ? prealloc_len : 4;
    t->entries = (dubsar_entry_t*)malloc(sizeof(dubsar_entry_t) * t->capacity);
    t->is_working = 1;
    return t;
}

dubsar_tablet_t* dubsar_tablet_create_table(const char *name) {
    dubsar_tablet_t *t = (dubsar_tablet_t*)malloc(sizeof(dubsar_tablet_t));
    strncpy(t->name, name ? name : "table", sizeof(t->name) - 1);
    t->name[sizeof(t->name) - 1] = '\0';
    t->shape = DUBSAR_TABLET_TABLE;
    t->count = 0;
    t->capacity = 8;
    t->entries = (dubsar_entry_t*)malloc(sizeof(dubsar_entry_t) * t->capacity);
    t->is_working = 1;
    return t;
}

void dubsar_tablet_free(dubsar_tablet_t *t) {
    if (t) {
        if (t->entries) free(t->entries);
        free(t);
    }
}

void dubsar_tablet_append(dubsar_tablet_t *t, dubsar_val_t val) {
    if (t->count >= t->capacity) {
        t->capacity *= 2;
        t->entries = (dubsar_entry_t*)realloc(t->entries, sizeof(dubsar_entry_t) * t->capacity);
    }
    int64_t next_idx = (int64_t)t->count;
    t->entries[t->count].key = dubsar_val_rat(dubsar_rat_make(next_idx, 1));
    t->entries[t->count].val = val;
    t->count++;
}

void dubsar_tablet_put(dubsar_tablet_t *t, dubsar_val_t key, dubsar_val_t val) {
    for (size_t i = 0; i < t->count; ++i) {
        // Compare keys
        int match = 0;
        if (t->entries[i].key.kind == key.kind) {
            if (key.kind == DUBSAR_VAL_RAT) {
                match = dubsar_rat_eq(t->entries[i].key.as.rat, key.as.rat);
            } else if (key.kind == DUBSAR_VAL_STR && t->entries[i].key.as.str && key.as.str) {
                match = !strcmp(t->entries[i].key.as.str, key.as.str);
            }
        }
        if (match) {
            t->entries[i].val = val;
            return;
        }
    }
    if (t->count >= t->capacity) {
        t->capacity *= 2;
        t->entries = (dubsar_entry_t*)realloc(t->entries, sizeof(dubsar_entry_t) * t->capacity);
    }
    t->entries[t->count].key = key;
    t->entries[t->count].val = val;
    t->count++;
}

dubsar_val_t dubsar_tablet_take(dubsar_tablet_t *t, dubsar_val_t key) {
    for (size_t i = 0; i < t->count; ++i) {
        int match = 0;
        if (t->entries[i].key.kind == key.kind) {
            if (key.kind == DUBSAR_VAL_RAT) {
                match = dubsar_rat_eq(t->entries[i].key.as.rat, key.as.rat);
            } else if (key.kind == DUBSAR_VAL_STR && t->entries[i].key.as.str && key.as.str) {
                match = !strcmp(t->entries[i].key.as.str, key.as.str);
            }
        }
        if (match) {
            return t->entries[i].val;
        }
    }
    return dubsar_val_empty();
}

int64_t dubsar_tablet_length(dubsar_tablet_t *t) {
    return t ? (int64_t)t->count : 0;
}

dubsar_val_t dubsar_tablet_first(dubsar_tablet_t *t) {
    if (t && t->count > 0) return t->entries[0].val;
    return dubsar_val_empty();
}

dubsar_val_t dubsar_tablet_last(dubsar_tablet_t *t) {
    if (t && t->count > 0) return t->entries[t->count - 1].val;
    return dubsar_val_empty();
}

dubsar_val_t dubsar_tablet_seek_nearest(dubsar_tablet_t *t, dubsar_val_t target) {
    if (!t || t->count == 0) return dubsar_val_empty();
    if (target.kind != DUBSAR_VAL_RAT) return t->entries[0].val;

    dubsar_rat_t best_diff = {0, 0};
    dubsar_val_t best_val = dubsar_val_empty();
    int first = 1;

    for (size_t i = 0; i < t->count; ++i) {
        if (t->entries[i].key.kind == DUBSAR_VAL_RAT) {
            dubsar_rat_t diff = dubsar_rat_abs(dubsar_rat_sub(t->entries[i].key.as.rat, target.as.rat));
            if (first || dubsar_rat_lt(diff, best_diff)) {
                best_diff = diff;
                best_val = t->entries[i].val;
                first = 0;
            }
        }
    }
    return best_val;
}

/* Archival lookups for standard seeded reference tablets */
dubsar_val_t dubsar_archive_take(const char *tablet_name, dubsar_val_t key) {
    if (!strcmp(tablet_name, "powers-of-two")) {
        if (key.kind == DUBSAR_VAL_STR && key.as.str) {
            if (!strncmp(key.as.str, "len-", 4)) {
                int64_t target_len = atoll(key.as.str + 4);
                int exp = 0;
                while ((1LL << exp) < target_len && exp < 62) exp++;
                if ((1LL << exp) == target_len) {
                    return dubsar_val_rat(dubsar_rat_make(exp, 1));
                }
            } else if (!strncmp(key.as.str, "2^", 2)) {
                int exp = atoi(key.as.str + 2);
                return dubsar_val_rat(dubsar_rat_make(1LL << exp, 1));
            }
        } else if (key.kind == DUBSAR_VAL_RAT) {
            int64_t exp = key.as.rat.num;
            if (exp >= 0 && exp <= 30) {
                return dubsar_val_rat(dubsar_rat_make(1LL << exp, 1));
            }
        }
    } else if (!strcmp(tablet_name, "reciprocals")) {
        if (key.kind == DUBSAR_VAL_RAT && key.as.rat.den == 1) {
            int64_t n = key.as.rat.num;
            if (n > 0) {
                return dubsar_val_rat(dubsar_rat_make(1, n));
            }
        }
    } else if (!strcmp(tablet_name, "right-triangles")) {
        if (key.kind == DUBSAR_VAL_STR && key.as.str) {
            if (!strcmp(key.as.str, "3-4-5")) {
                return dubsar_val_triangle((dubsar_triangle_t){{3,1}, {4,1}, {5,1}, 1});
            } else if (!strcmp(key.as.str, "5-12-13")) {
                return dubsar_val_triangle((dubsar_triangle_t){{5,1}, {12,1}, {13,1}, 1});
            } else if (!strcmp(key.as.str, "8-15-17")) {
                return dubsar_val_triangle((dubsar_triangle_t){{8,1}, {15,1}, {17,1}, 1});
            } else if (!strcmp(key.as.str, "20-21-29")) {
                return dubsar_val_triangle((dubsar_triangle_t){{20,1}, {21,1}, {29,1}, 1});
            }
        }
    } else if (!strcmp(tablet_name, "inclinations")) {
        if (key.kind == DUBSAR_VAL_STR && key.as.str) {
            if (!strcmp(key.as.str, "gentle-ramp")) return dubsar_val_inclination(dubsar_make_inclination((dubsar_rat_t){1,1}, (dubsar_rat_t){5,1}));
            if (!strcmp(key.as.str, "standard-ramp")) return dubsar_val_inclination(dubsar_make_inclination((dubsar_rat_t){1,1}, (dubsar_rat_t){3,1}));
            if (!strcmp(key.as.str, "steep-ramp")) return dubsar_val_inclination(dubsar_make_inclination((dubsar_rat_t){1,1}, (dubsar_rat_t){2,1}));
            if (!strcmp(key.as.str, "diagonal-slope")) return dubsar_val_inclination(dubsar_make_inclination((dubsar_rat_t){1,1}, (dubsar_rat_t){1,1}));
            if (!strcmp(key.as.str, "wall-batter")) return dubsar_val_inclination(dubsar_make_inclination((dubsar_rat_t){6,1}, (dubsar_rat_t){1,1}));
        }
    }
    return dubsar_val_empty();
}

/* ==============================================================================
 * 6. Harmonic Analysis: Discrete & Fast Fourier Transforms
 * ============================================================================== */

dubsar_tablet_t* dubsar_tablet_dft(dubsar_tablet_t *sig, int inverse) {
    size_t N = sig ? sig->count : 0;
    dubsar_tablet_t *out = dubsar_tablet_create_sequence("dft", N);
    if (N == 0) return out;

    int sign = inverse ? 1 : -1;
    dubsar_rat_t norm = inverse ? (dubsar_rat_t){1, (int64_t)N} : (dubsar_rat_t){1, 1};

    for (size_t k = 0; k < N; ++k) {
        dubsar_rat_t acc_x = {0, 1};
        dubsar_rat_t acc_y = {0, 1};
        for (size_t n = 0; n < N; ++n) {
            dubsar_val_t v = sig->entries[n].val;
            dubsar_directed_t sample;
            if (v.kind == DUBSAR_VAL_DIRECTED) {
                sample = v.as.directed;
            } else if (v.kind == DUBSAR_VAL_RAT) {
                sample = dubsar_directed_make(v.as.rat, NULL, dubsar_direction_from_turn((dubsar_turn_t){{0, 1}}));
            } else {
                sample = dubsar_directed_make((dubsar_rat_t){0, 1}, NULL, dubsar_direction_from_turn((dubsar_turn_t){{0, 1}}));
            }
            int64_t turn_num = (int64_t)k * (int64_t)n * sign;
            dubsar_turn_t rot = dubsar_turn_make(turn_num, (int64_t)N);
            dubsar_directed_t rotated = dubsar_directed_rotate(sample, rot);
            dubsar_direction_t rd = rotated.direction.has_turn
                ? dubsar_direction_from_turn(rotated.direction.turn)
                : rotated.direction;
            acc_x = dubsar_rat_add(acc_x, dubsar_rat_mul(rotated.magnitude, rd.dx));
            acc_y = dubsar_rat_add(acc_y, dubsar_rat_mul(rotated.magnitude, rd.dy));
        }
        dubsar_rat_t mag_sq = dubsar_rat_add(dubsar_rat_square(acc_x), dubsar_rat_square(acc_y));
        dubsar_rat_t mag;
        if (mag_sq.num == 0) {
            mag = (dubsar_rat_t){0, 1};
        } else if (!dubsar_rat_is_square(mag_sq, &mag)) {
            mag = dubsar_rat_sqrt_babylonian(mag_sq, 4);
        }
        mag = dubsar_rat_mul(mag, norm);
        dubsar_direction_t dir = dubsar_direction_from_run_rise(acc_x, acc_y);
        dubsar_tablet_append(out, dubsar_val_directed(dubsar_directed_make(mag, NULL, dir)));
    }
    return out;
}

static dubsar_tablet_t* fft_recursive_internal(dubsar_tablet_t *sig, int inverse) {
    size_t N = sig->count;
    if (N <= 1) {
        dubsar_tablet_t *res = dubsar_tablet_create_sequence("fft_leaf", N);
        if (N == 1) dubsar_tablet_append(res, sig->entries[0].val);
        return res;
    }
    dubsar_tablet_t *even = dubsar_tablet_create_sequence("even", N / 2);
    dubsar_tablet_t *odd = dubsar_tablet_create_sequence("odd", N / 2);
    for (size_t i = 0; i < N; i += 2) {
        dubsar_tablet_append(even, sig->entries[i].val);
        dubsar_tablet_append(odd, sig->entries[i + 1].val);
    }
    dubsar_tablet_t *fft_even = fft_recursive_internal(even, inverse);
    dubsar_tablet_t *fft_odd = fft_recursive_internal(odd, inverse);
    dubsar_tablet_free(even);
    dubsar_tablet_free(odd);

    dubsar_tablet_t *out = dubsar_tablet_create_sequence("fft_merge", N);
    for (size_t i = 0; i < N; ++i) {
        dubsar_tablet_append(out, dubsar_val_empty());
    }

    int sign = inverse ? 1 : -1;
    for (size_t k = 0; k < N / 2; ++k) {
        dubsar_val_t ev_val = fft_even->entries[k].val;
        dubsar_val_t od_val = fft_odd->entries[k].val;
        dubsar_directed_t ev_dir = (ev_val.kind == DUBSAR_VAL_DIRECTED) ? ev_val.as.directed : dubsar_directed_make(ev_val.as.rat, NULL, dubsar_direction_from_turn((dubsar_turn_t){{0, 1}}));
        dubsar_directed_t od_dir = (od_val.kind == DUBSAR_VAL_DIRECTED) ? od_val.as.directed : dubsar_directed_make(od_val.as.rat, NULL, dubsar_direction_from_turn((dubsar_turn_t){{0, 1}}));

        dubsar_turn_t twiddle = dubsar_turn_make((int64_t)k * sign, (int64_t)N);
        dubsar_directed_t twiddled_odd = dubsar_directed_rotate(od_dir, twiddle);

        // out[k] = ev + twiddled_odd
        dubsar_directed_t p1 = dubsar_directed_add(ev_dir, twiddled_odd);
        // out[k + N/2] = ev - twiddled_odd = ev + rotate(twiddled_odd, half-turn)
        dubsar_directed_t neg_twiddled = dubsar_directed_rotate(twiddled_odd, dubsar_turn_make(1, 2));
        dubsar_directed_t p2 = dubsar_directed_add(ev_dir, neg_twiddled);

        out->entries[k].val = dubsar_val_directed(p1);
        out->entries[k + N / 2].val = dubsar_val_directed(p2);
    }
    dubsar_tablet_free(fft_even);
    dubsar_tablet_free(fft_odd);
    return out;
}

dubsar_tablet_t* dubsar_tablet_fft(dubsar_tablet_t *sig, int inverse) {
    size_t N = sig ? sig->count : 0;
    if (N == 0) return dubsar_tablet_create_sequence("fft", 0);
    // Check power of 2
    if ((N & (N - 1)) != 0) {
        // Fallback to reference DFT
        return dubsar_tablet_dft(sig, inverse);
    }
    dubsar_tablet_t *out = fft_recursive_internal(sig, inverse);
    if (inverse) {
        dubsar_rat_t norm = {1, (int64_t)N};
        for (size_t i = 0; i < N; ++i) {
            if (out->entries[i].val.kind == DUBSAR_VAL_DIRECTED) {
                out->entries[i].val.as.directed.magnitude = dubsar_rat_mul(out->entries[i].val.as.directed.magnitude, norm);
            }
        }
    }
    return out;
}

/* ==============================================================================
 * 7. Program Execution Environment & Input Driver
 * ============================================================================== */

void dubsar_init_env(int argc, char **argv) {
    for (int i = 1; i < argc; ++i) {
        if (!strncmp(argv[i], "--input=", 8)) {
            g_dubsar_env.input_arg = argv[i] + 8;
        } else if (!strcmp(argv[i], "--input") && i + 1 < argc) {
            g_dubsar_env.input_arg = argv[++i];
        }
    }
}

static int64_t parse_i64_checked(const char *s, const char **end_out) {
    errno = 0;
    char *end = NULL;
    long long v = strtoll(s, &end, 10);
    if (errno == ERANGE) {
        dubsar_overflow_trap("input parsing");
    }
    if (end_out) *end_out = end;
    return (int64_t)v;
}

static dubsar_rat_t parse_number_str(const char *s) {
    while (*s == ' ') s++;
    int sign = 1;
    if (*s == '-') { sign = -1; s++; }
    else if (*s == '+') { s++; }

    // Check for sexagesimal ';'
    const char *semi = strchr(s, ';');
    if (semi) {
        int64_t whole = parse_i64_checked(s, NULL);
        dubsar_rat_t res = {whole, 1};
        const char *p = semi + 1;
        uint64_t place_den = 60;
        while (*p) {
            while (*p == ' ' || *p == ',') p++;
            if (!*p) break;
            if (place_den > (uint64_t)INT64_MAX) {
                dubsar_overflow_trap("input parsing");
            }
            int64_t digit = parse_i64_checked(p, NULL);
            dubsar_rat_t part = dubsar_rat_make(digit, (int64_t)place_den);
            res = dubsar_rat_add(res, part);
            while (*p && *p != ',') p++;
            if (*p == ',' && u64_mul_overflow(place_den, 60ULL, &place_den)) {
                dubsar_overflow_trap("input parsing");
            }
        }
        if (sign < 0) res = dubsar_rat_neg(res);
        return dubsar_rat_reduce(res);
    }

    // Check for decimal dot '.'
    const char *dot = strchr(s, '.');
    if (dot) {
        char buf[64];
        size_t idx = 0;
        int64_t decimals = 0;
        int after_dot = 0;
        for (const char *p = s; *p && idx < sizeof(buf) - 1; p++) {
            if (*p == '.') {
                after_dot = 1;
            } else if (*p >= '0' && *p <= '9') {
                buf[idx++] = *p;
                if (after_dot) decimals++;
            }
        }
        buf[idx] = '\0';
        int64_t num = parse_i64_checked(buf, NULL);
        uint64_t den = 1;
        for (int64_t i = 0; i < decimals; ++i) {
            if (u64_mul_overflow(den, 10ULL, &den) || den > (uint64_t)INT64_MAX) {
                dubsar_overflow_trap("input parsing");
            }
        }
        dubsar_rat_t res = dubsar_rat_make(num, (int64_t)den);
        if (sign < 0) res = dubsar_rat_neg(res);
        return res;
    }

    // Check for fraction '/'
    const char *slash = strchr(s, '/');
    if (slash) {
        int64_t num = parse_i64_checked(s, NULL);
        int64_t den = parse_i64_checked(slash + 1, NULL);
        dubsar_rat_t res = dubsar_rat_make(num, den);
        if (sign < 0) res = dubsar_rat_neg(res);
        return res;
    }

    if (sign < 0) {
        char neg_buf[128];
        snprintf(neg_buf, sizeof(neg_buf), "-%s", s);
        return (dubsar_rat_t){parse_i64_checked(neg_buf, NULL), 1};
    }
    int64_t num = parse_i64_checked(s, NULL);
    return (dubsar_rat_t){num, 1};
}

dubsar_rat_t dubsar_read_input_rat(const char *prompt) {
    if (g_dubsar_env.input_arg && !g_dubsar_env.input_consumed) {
        g_dubsar_env.input_consumed = 1;
        return parse_number_str(g_dubsar_env.input_arg);
    }
    if (prompt && prompt[0]) {
        printf("%s: ", prompt);
        fflush(stdout);
    }
    char line[256];
    if (fgets(line, sizeof(line), stdin)) {
        size_t len = strlen(line);
        if (len > 0 && line[len - 1] == '\n') line[len - 1] = '\0';
        return parse_number_str(line);
    }
    return (dubsar_rat_t){0, 1};
}

dubsar_val_t dubsar_read_input_val(const char *prompt) {
    char line_buf[256];
    line_buf[0] = '\0';
    if (g_dubsar_env.input_arg && !g_dubsar_env.input_consumed) {
        g_dubsar_env.input_consumed = 1;
        strncpy(line_buf, g_dubsar_env.input_arg, sizeof(line_buf) - 1);
        line_buf[sizeof(line_buf) - 1] = '\0';
    } else {
        if (prompt && prompt[0]) {
            printf("%s: ", prompt);
            fflush(stdout);
        }
        if (fgets(line_buf, sizeof(line_buf), stdin)) {
            size_t len = strlen(line_buf);
            if (len > 0 && line_buf[len - 1] == '\n') line_buf[len - 1] = '\0';
        }
    }

    char *s = line_buf;
    while (*s == ' ') s++;
    if (!*s) return dubsar_val_empty();

    char num_part[128];
    char unit_part[128];
    num_part[0] = '\0';
    unit_part[0] = '\0';

    char *space = strchr(s, ' ');
    if (space) {
        size_t n_len = (size_t)(space - s);
        if (n_len >= sizeof(num_part)) n_len = sizeof(num_part) - 1;
        strncpy(num_part, s, n_len);
        num_part[n_len] = '\0';
        char *u = space + 1;
        while (*u == ' ') u++;
        strncpy(unit_part, u, sizeof(unit_part) - 1);
        unit_part[sizeof(unit_part) - 1] = '\0';
    } else {
        strncpy(num_part, s, sizeof(num_part) - 1);
        num_part[sizeof(num_part) - 1] = '\0';
    }

    dubsar_rat_t rat = parse_number_str(num_part);
    const char *unit = NULL;
    if (unit_part[0]) {
        unit = strdup(unit_part);
    } else if (prompt) {
        char p_lower[256];
        size_t plen = strlen(prompt);
        if (plen >= sizeof(p_lower)) plen = sizeof(p_lower) - 1;
        for (size_t i = 0; i < plen; ++i) {
            p_lower[i] = (char)tolower((unsigned char)prompt[i]);
        }
        p_lower[plen] = '\0';

        if (strstr(p_lower, "in days") || strstr(p_lower, "in day") || strstr(prompt, "in 𒌓")) {
            unit = "day";
        } else if (strstr(p_lower, "in hours") || strstr(p_lower, "in hour")) {
            unit = "hour";
        } else if (strstr(p_lower, "in minutes") || strstr(p_lower, "in minute")) {
            unit = "minute";
        } else if (strstr(p_lower, "in seconds") || strstr(p_lower, "in second")) {
            unit = "second";
        } else if (strstr(p_lower, "in months") || strstr(p_lower, "in month") || strstr(prompt, "in 𒌗")) {
            unit = "month";
        } else if (strstr(p_lower, "in years") || strstr(p_lower, "in year") || strstr(prompt, "in 𒈬")) {
            unit = "year";
        }
    }

    if (unit) {
        return dubsar_val_quant(rat, unit);
    }
    return dubsar_val_rat(rat);
}
