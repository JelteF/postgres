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

#ifdef NOT_USED
static int bitsLen64(uint64_t x) {
	return 64 - __builtin_clzll(x);
}

double pack64(uint64_t m, int e) {
	if((m & (1ULL<<52)) != 0)
		m = (m&~(1ULL<<52)) | ((uint64_t)(1075+e)<<52);
	double f;
	memcpy(&f, &m, sizeof f);
	return f;
}

double Parse(uint64_t d, int p) {
	int b = bitsLen64(d);
	int lp = log2Pow10(p);
	int e = 53 - b - lp;
	if (e > 1074)
		e = 1074;
	unrounded u = uscale(d<<(64-b), prescale(e-(64-b), p, lp));
	int adj = (u >= (1ULL<<55)-2);
	u = (u>>adj) | u&1;
	e -= adj;
	uint64_t m = uround(u);
	return pack64(m, -e);
}
#endif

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

#ifdef NOT_USED
static int isDigit(char c) {
	return (unsigned char)(c-'0') <= 9;
}

static double uscalecStrtod(char *s, char *e) {
	// Read digits.
	const int maxDigits = 19;
	uint64_t d = 0;
	int frac = 0;
	int i = 0;
	int len = e - s;
	for(; i < len && isDigit(s[i]); i++)
		d = d*10 + s[i] - '0';
	if(i > maxDigits)
		return 0;
	if(i < len && s[i] == '.') {
		i++;
		for(; i < len && isDigit(s[i]); i++) {
			d = d*10 + s[i] - '0';
			frac++;
		}
		if(i == 1 || i > maxDigits+1)
			return 0;
	}
	if(i == 0)
		return 0;

	// Read exponent.
	int p = 0;
	if(i < len && (s[i] == 'e' || s[i] == 'E')) {
		i++;
		int sign = +1;
		if(i < len) {
			if(s[i] == '-') {
				sign = -1;
				i++;
			} else if(s[i] == '+') {
				i++;
			}
		}
		if(i >= len || len-i > 3)
			return 0;
		for(; i < len && isDigit(s[i]); i++)
			p = p*10 + s[i] - '0';
		p *= sign;
	}
	if(i != len)
		return 0;
	return Parse(d, p-frac);
}

#endif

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
