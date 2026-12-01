// Every docs/V014_CONTRACT.md §9 vector, through the same code the device runs
// (crypto.h HMAC/HKDF above a portable SHA-256; portable Montgomery modexp).
#include "contract_vectors.h"
#include "host_platform.h"

#include <cassert>
#include <cstdio>

int main() {
    const char *failure = runContractVectors();
    if (failure)
        std::printf("VECTORS FAIL %s\n", failure);
    assert(!failure);
}
