/*---------------------------------------------------------------------------
 *
 * Conversion between floating-point numbers and decimal using
 * "unrounded scaling".
 *
 * Portions Copyright (c) 2026, PostgreSQL Global Development Group
 *
 * IDENTIFICATION
 *	  src/include/common/uscale.h
 *
 *---------------------------------------------------------------------------
 */
#ifndef USCALE_H
#define USCALE_H

extern uint64 uscale_shortest_double(double f, int32 *exponent);
extern uint32 uscale_shortest_float(float f, int32 *exponent);

extern bool uscale_strtod(const char *str, const char **endptr, double *result);
extern bool uscale_strtof(const char *str, const char **endptr, float *result);

#endif							/* USCALE_H */
