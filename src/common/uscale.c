/*---------------------------------------------------------------------------
 *
 * Conversion between floating-point numbers and decimal using
 * "unrounded scaling".
 *
 * Portions Copyright (c) 2026, PostgreSQL Global Development Group
 *
 * IDENTIFICATION
 *	  src/common/uscale.c
 *
 * This is based on bench/uscalec/ftoa.c from github.com/rsc/fpfmt, a C
 * implementation of the algorithms described in https://research.swtch.com/fp
 * and proven correct in https://research.swtch.com/fp-proof.  The Go
 * standard library ships the same algorithms as internal/strconv/uscale.go.
 * The original copyright notice follows:
 *
 * Copyright 2025 The Go Authors. All rights reserved.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are
 * met:
 *
 *    * Redistributions of source code must retain the above copyright
 * notice, this list of conditions and the following disclaimer.
 *    * Redistributions in binary form must reproduce the above
 * copyright notice, this list of conditions and the following disclaimer
 * in the documentation and/or other materials provided with the
 * distribution.
 *    * Neither the name of Google LLC nor the names of its
 * contributors may be used to endorse or promote products derived from
 * this software without specific prior written permission.
 *
 * THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
 * "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
 * LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
 * A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
 * OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
 * SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
 * LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
 * DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
 * THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
 * (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
 * OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 *
 *---------------------------------------------------------------------------
 */
#ifndef FRONTEND
#include "postgres.h"
#else
#include "postgres_fe.h"
#endif

#include <errno.h>
#include <math.h>

#include "common/uscale.h"
#include "port/pg_bitutils.h"
#include "uscale_table.h"

#if !defined(HAVE_INT128) && defined(_MSC_VER) && defined(_M_X64)
#include <intrin.h>
#endif

/*
 * Upstream's output is always the shortest possible. But we adjust that
 * slightly to improve portability: we avoid outputting the exact midpoint
 * value between two representable floats, since that relies on the reader
 * getting the round-to-even rule correct, which seems to be the common
 * failure mode. This matches what our copy of Ryu used to do.
 *
 * Defining this to 1 would restore the upstream behavior.
 */
#define STRICTLY_SHORTEST 0

// mul64 returns the high 64 bits of a*b and stores the low 64 bits in *lo.
static inline uint64_t mul64(uint64_t a, uint64_t b, uint64_t *lo) {
#if defined(HAVE_INT128)
	uint128 full = (uint128)a * b;
	*lo = (uint64_t)full;
	return (uint64_t)(full>>64);
#elif defined(_MSC_VER) && defined(_M_X64)
	uint64_t hi;
	*lo = _umul128(a, b, &hi);
	return hi;
#else
	uint64_t aLo = a & 0xFFFFFFFF, aHi = a >> 32;
	uint64_t bLo = b & 0xFFFFFFFF, bHi = b >> 32;
	uint64_t loLo = aLo * bLo, hiLo = aHi * bLo, loHi = aLo * bHi, hiHi = aHi * bHi;
	uint64_t cross = (loLo>>32) + (hiLo&0xFFFFFFFF) + loHi;
	*lo = (cross<<32) | (loLo&0xFFFFFFFF);
	return (hiLo>>32) + (cross>>32) + hiHi;
#endif
}

static uint64_t rotateRight64(uint64_t x, int s) {
	return (x>>s) | (x<<(64-s));
}

static void trimZeros(uint64_t x, int p, uint64_t *xp, int *pp) {
	const uint64_t maxUint64 = ~0ULL;
	const uint64_t div1e8m = 0xc767074b22e90e21ULL;
	const uint64_t div1e4m = 0xd288ce703afb7e91ULL;
	const uint64_t div1e2m = 0x8f5c28f5c28f5c29ULL;
	const uint64_t div1e1m = 0xcccccccccccccccdULL;
	const uint64_t div1e8le = maxUint64 / 100000000;
	const uint64_t div1e4le = maxUint64 / 10000;
	const uint64_t div1e2le = maxUint64 / 100;
	const uint64_t div1e1le = maxUint64 / 10;

	uint64_t d;

	// Cut 1 zero, or else return.
	if ((d = rotateRight64(x*div1e1m, 1)) <= div1e1le) {
		x = d;
		p++;
	} else {
		*xp = x;
		*pp = p;
		return;
	}

	// Cut 8 zeros, then 4, then 2, then 1.
	if ((d = rotateRight64(x*div1e8m, 8)) <= div1e8le) {
		x = d;
		p += 8;
	}
	if ((d = rotateRight64(x*div1e4m, 4)) <= div1e4le) {
		x = d;
		p += 4;
	}
	if ((d = rotateRight64(x*div1e2m, 2)) <= div1e2le) {
		x = d;
		p += 2;
	}
	if ((d = rotateRight64(x*div1e1m, 1)) <= div1e1le) {
		x = d;
		p += 1;
	}
	*xp = x;
	*pp = p;
}

static void unpack64(double f, uint64_t *mp, int *ep) {
	uint64_t b;
	memcpy(&b, &f, sizeof f);
	uint64_t m = (b&((1ULL<<52)-1))<<11;
	int e = ((b>>52)&((1<<11)-1)) - 1086;
	if (e == -1086) {
		e = -1085;
		int s = 63 - pg_leftmost_one_pos64(m);
		m <<= s;
		e -= s;
	} else {
		m |= 1ULL<< 63;
	}
	*mp = m;
	*ep = e;
}

typedef uint64_t unrounded;

static uint64_t ufloor(unrounded u) { return (u+0) >> 2; }
static uint64_t uceil(unrounded u) { return (u+3) >> 2; }
static uint64_t unudge(unrounded u, int d) { return u + d; }
static uint64_t uround(unrounded u) { return (u + 1 + ((u>>2)&1)) >> 2; }

static int log10Pow2(int x) {
	return (x * 78913) >> 18;
}

static int log2Pow10(int x) {
	return (x * 108853) >> 15;
}

static int skewed(int e) {
	return (e*631305 - 261663) >> 21;
}


typedef struct Digits Digits;
struct Digits {
	uint64_t d;
	int p;
};

typedef struct Scalers Scalers;
struct Scalers {
	uint64_t pmHi;
	uint64_t pmLo;
	int s;
};

static Scalers prescale(int e, int p, int lp) {
	Assert(p >= pow10Min && p <= pow10Max);
	int s = -(e + lp + 3);
	Scalers pre;
	p -= pow10Min;
	pre.pmHi = pow10Tab[p][0];
	pre.pmLo = pow10Tab[p][1];
	pre.s = s;
	return pre;
}

static unrounded uscale(uint64_t x, Scalers c) {
	//printf("uscale x=%#llx c=%#llx %#llx %d\n", x, c.pmHi, c.pmLo, c.s);
	uint64_t mid1;
	uint64_t hi = mul64(x, c.pmHi, &mid1);
	//printf("hi=%#llx mid1=%#llx\n", hi, mid1);
	uint64_t sticky = 1;
	if ((hi & ((1ULL<<c.s)-1)) == 0) {
		uint64_t lo2;
		uint64_t mid2 = mul64(x, c.pmLo, &lo2);
		//printf("mid2=%#llx\n", mid2);
		sticky = (mid1-mid2 > 1);
		hi -= mid1 < mid2;
	}
	return (hi>>c.s) | sticky;
}

static int bitsLen64(uint64_t x) {
	return pg_leftmost_one_pos64(x) + 1;
}

static double pack64(uint64_t m, int e) {
	if((m & (1ULL<<52)) != 0)
		m = (m&~(1ULL<<52)) | ((uint64_t)(1075+e)<<52);
	double f;
	memcpy(&f, &m, sizeof f);
	return f;
}

static double Parse(uint64_t d, int p) {
	int b = bitsLen64(d);
	int lp = log2Pow10(p);
	int e = 53 - b - lp;
	if (e > 1074)
		e = 1074;
	Scalers c = prescale(e-(64-b), p, lp);
	// The value is below a quarter of the smallest subnormal, so it
	// rounds to zero. uscale can't handle such shifts in C.
	if (c.s >= 64)
		return 0;
	unrounded u = uscale(d<<(64-b), c);
	int adj = (u >= (1ULL<<55)-2);
	u = (u>>adj) | (u&1);
	e -= adj;
	if (1075-e > 2046)
		return HUGE_VAL;
	uint64_t m = uround(u);
	return pack64(m, -e);
}

static float pack32(uint64_t m, int e) {
	uint32_t b = m;
	if((m & (1ULL<<23)) != 0)
		b = (m&~(1ULL<<23)) | ((uint32_t)(150+e)<<23);
	float f;
	memcpy(&f, &b, sizeof f);
	return f;
}

// Parse32 is Parse for floats.
static float Parse32(uint64_t d, int p) {
	int b = bitsLen64(d);
	int lp = log2Pow10(p);
	int e = 24 - b - lp;
	if (e > 149)
		e = 149;
	Scalers c = prescale(e-(64-b), p, lp);
	// The value is below a quarter of the smallest subnormal, so it
	// rounds to zero. uscale can't handle such shifts in C.
	if (c.s >= 64)
		return 0;
	unrounded u = uscale(d<<(64-b), c);
	int adj = (u >= (1ULL<<26)-2);
	u = (u>>adj) | (u&1);
	e -= adj;
	if (150-e > 254)
		return HUGE_VALF;
	uint64_t m = uround(u);
	return pack32(m, -e);
}

// Short computes the shortest decimal d * 10**p for m * 2**e, where m is
// left-justified, b0 is the number of zero bits below the mantissa of a
// normal number (11 for double, 40 for float), and minExp is the e of the
// smallest normal number.
static void Short(uint64_t m, int e, int b0, int minExp, uint64_t *dp, int *pp) {
	int p;
	uint64_t min;
	int b = b0;
	if (m == 1ULL<<63 && e > minExp) {
		p = -skewed(e+b);
		min = m - (1ULL<<(b-2));
	} else {
		if (e < minExp) {
			b = b0 + (minExp - e);
		}
		p = -log10Pow2(e+b);
		min = m - (1ULL<<(b-1));
	}
	uint64_t max = m + (1ULL<<(b-1));

#if STRICTLY_SHORTEST
	int odd = (m>>b) & 1;
#else
	int odd = 1;
#endif
	Scalers pre = prescale(e, p, log2Pow10(p));
	uint64_t dmin = uceil(unudge(uscale(min, pre), +odd));
	uint64_t dmax = ufloor(unudge(uscale(max, pre), -odd));

	//printf("cshort f=%.17g m=%#llx e=%d p=%d b=%d odd=%d\nmin=%#llx max=%#llx dmin=%lld dmax=%lld d0=%lld\n",
	//	f, m, e, p, b, odd, min, max, dmin, dmax, d0);

	uint64_t d0 = dmax / 10 * 10;
	if (d0 >= dmin) {
		trimZeros(dmax/10, -(p-1), dp, pp);
		return;
	}
	uint64_t d = dmin;
	if (d < dmax)
		d = uround(uscale(m, pre));
	*dp = d;
	*pp = -p;
}

static int isDigit(char c) {
	return (unsigned char)(c-'0') <= 9;
}

// scanDecimal reads a plain decimal number from s: an optional sign, digits
// with an optional decimal point, and an optional exponent. It stores its
// value as (-1)***negp * *dp * 10***pp, the number of digits of *dp in
// *ndp, and in *endp where strtod would stop reading. Only the first 19
// significant digits are kept in *dp; if any of the others is non-zero,
// *truncp is set, and the value is strictly between *dp and *dp+1 (times
// 10***pp). It returns 0 for anything that should be left to strtod:
// input without digits (including "inf" and "nan") and hexadecimal input.
static int scanDecimal(const char *s, const char **endp, int *negp, uint64_t *dp, int *pp, int *ndp, int *truncp) {
	const int maxDigits = 19;
	uint64_t d = 0;
	int nd = 0;
	int p = 0;
	int any = 0;
	int trunc = 0;

	*negp = 0;
	if(*s == '+' || *s == '-') {
		*negp = *s == '-';
		s++;
	}
	if(s[0] == '0' && (s[1] == 'x' || s[1] == 'X'))
		return 0;

	// Read digits, skipping leading zeros.
	for(; isDigit(*s); s++) {
		any = 1;
		if(nd == 0 && *s == '0')
			continue;
		if(nd == maxDigits)
			break;
		d = d*10 + *s - '0';
		nd++;
	}
	// Integer digits beyond the first maxDigits only scale the value.
	for(; isDigit(*s); s++) {
		p++;
		trunc |= *s != '0';
	}
	if(*s == '.') {
		for(s++; isDigit(*s); s++) {
			any = 1;
			if(nd == maxDigits)
				break;
			p--;
			if(nd == 0 && *s == '0')
				continue;
			d = d*10 + *s - '0';
			nd++;
		}
		for(; isDigit(*s); s++)
			trunc |= *s != '0';
	}
	if(!any)
		return 0;

	// Read exponent. Without digits, the 'e' is not part of the number.
	if(*s == 'e' || *s == 'E') {
		const char *t = s+1;
		int sign = +1;
		if(*t == '-') {
			sign = -1;
			t++;
		} else if(*t == '+') {
			t++;
		}
		if(isDigit(*t)) {
			int x = 0;
			for(; isDigit(*t); t++) {
				// Large enough to fail the range check below.
				if(x < 100000)
					x = x*10 + *t - '0';
			}
			p += sign*x;
			s = t;
		}
	}

	*endp = s;
	*dp = d;
	*pp = p;
	*ndp = nd;
	*truncp = trunc;
	return 1;
}

// parseLead64 returns d * 10**p as a double, where lead is the decimal
// exponent of its leading digit. The value is in [10**lead, 10**(lead+1)).
// Below 1e-324 it rounds to zero (the smallest subnormal is about
// 4.9e-324), and from 1e309 on it overflows (DBL_MAX is about 1.8e308). In
// between, p is within the range of pow10Tab.
static double parseLead64(uint64_t d, int p, int lead) {
	if(lead < -324)
		return 0;
	if(lead > 308)
		return HUGE_VAL;
	return Parse(d, p);
}

// parseLead32 is parseLead64 for floats. The smallest subnormal float is
// about 1.4e-45 and FLT_MAX is about 3.4e38.
static float parseLead32(uint64_t d, int p, int lead) {
	if(lead < -46)
		return 0;
	if(lead > 38)
		return HUGE_VALF;
	return Parse32(d, p);
}

// uscale_strtod is a fast path for strtod. If it returns true, *result and
// *endptr are what strtod would have produced, and errno is set to ERANGE
// if the result overflowed or underflowed to zero. Unlike some strtod
// implementations, it does not set ERANGE for non-zero results whose exact
// value is below the smallest normal number. If it returns false, the
// caller has to use strtod.
bool uscale_strtod(const char *str, const char **endptr, double *result) {
	int neg, p, nd, trunc;
	uint64_t d;
	if(!scanDecimal(str, endptr, &neg, &d, &p, &nd, &trunc))
		return false;
	double f = 0;
	if(d != 0) {
		f = parseLead64(d, p, p+nd-1);
		// With more than 19 digits, the value is strictly between d and
		// d+1 (times 10**p). If those round to the same double, so does
		// the value. Otherwise it is very close to a halfway point, and
		// only all its digits can tell which way it rounds.
		if(trunc && parseLead64(d+1, p, p+nd-1) != f)
			return false;
		if(f == 0 || isinf(f))
			errno = ERANGE;
	}
	*result = neg ? -f : f;
	return true;
}

// uscale_strtof is uscale_strtod for strtof. It rounds the decimal value
// directly to a float, so it does not suffer from double rounding.
bool uscale_strtof(const char *str, const char **endptr, float *result) {
	int neg, p, nd, trunc;
	uint64_t d;
	if(!scanDecimal(str, endptr, &neg, &d, &p, &nd, &trunc))
		return false;
	float f = 0;
	if(d != 0) {
		f = parseLead32(d, p, p+nd-1);
		if(trunc && parseLead32(d+1, p, p+nd-1) != f)
			return false;
		if(f == 0 || isinf(f))
			errno = ERANGE;
	}
	*result = neg ? -f : f;
	return true;
}

static void unpack32(float f, uint64_t *mp, int *ep) {
	uint32_t b;
	memcpy(&b, &f, sizeof f);
	uint64_t m = (uint64_t)(b&((1U<<23)-1))<<40;
	int e = ((b>>23)&((1<<8)-1)) - 190;
	if (e == -190) {
		e = -189;
		int s = 63 - pg_leftmost_one_pos64(m);
		m <<= s;
		e -= s;
	} else {
		m |= 1ULL<< 63;
	}
	*mp = m;
	*ep = e;
}

// uscale_shortest_double returns the shortest decimal mantissa of a finite,
// strictly positive double, and stores its decimal exponent in *exponent.
uint64 uscale_shortest_double(double f, int32 *exponent) {
	uint64_t m, d;
	int e, p;
	unpack64(f, &m, &e);
	Short(m, e, 11, -1085, &d, &p);
	*exponent = p;
	return d;
}

// uscale_shortest_float is uscale_shortest_double for floats.
uint32 uscale_shortest_float(float f, int32 *exponent) {
	uint64_t m, d;
	int e, p;
	unpack32(f, &m, &e);
	Short(m, e, 40, -189, &d, &p);
	*exponent = p;
	return (uint32)d;
}
