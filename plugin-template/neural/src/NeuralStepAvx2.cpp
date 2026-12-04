// The network's per-sample step compiled with AVX2, for compilers without per-function targets (MSVC): CMakeLists.txt
// builds this file alone with /arch:AVX2 and defines VCH_STEP_UNIT; NeuralEngine.h calls stepAvx2 where CPUID shows
// AVX2 and its own plain step elsewhere. Nothing here runs before that check (no initialisers), and the step body is
// static – its copy compiled here never replaces the plain one at link time.

#define VCH_STEP_AVX2_UNIT 1
#include "NeuralEngine.h"

namespace vch
{
    float stepAvx2 (VCH_STEP_PARAMS) { return stepBody (h, c, g, x, echoIn, levels, k); }
} // namespace vch
