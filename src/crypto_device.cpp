// Device implementations of the crypto platform hooks (crypto.h, dh.h).
#include "crypto.h"
#include "dh.h"

#include <esp_random.h>
#include <mbedtls/bignum.h>

void secureRandom(uint8_t *out, size_t n) {
    // True RNG while the radio is on (always the case when pairing over Wi-Fi).
    esp_fill_random(out, n);
}

bool dhModExp(const uint8_t *base, const uint8_t *exp, size_t expLength, uint8_t *out) {
    mbedtls_mpi b, e, p, r;
    mbedtls_mpi_init(&b);
    mbedtls_mpi_init(&e);
    mbedtls_mpi_init(&p);
    mbedtls_mpi_init(&r);
    int err = mbedtls_mpi_read_binary(&b, base, DH_BYTES);
    if (!err)
        err = mbedtls_mpi_read_binary(&e, exp, expLength);
    if (!err)
        err = mbedtls_mpi_read_binary(&p, DH_GROUP14_P, DH_BYTES);
    if (!err)
        err = mbedtls_mpi_exp_mod(&r, &b, &e, &p, nullptr);
    if (!err)
        err = mbedtls_mpi_write_binary(&r, out, DH_BYTES);
    mbedtls_mpi_free(&b);
    mbedtls_mpi_free(&e); // mbedtls_mpi_free zeroizes limbs.
    mbedtls_mpi_free(&p);
    mbedtls_mpi_free(&r);
    return err == 0;
}
