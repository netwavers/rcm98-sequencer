/* Fast float64-state DF2T stereo biquad filter for RCM98 mixer EQ. */

#include <math.h>

static inline double flush_denormal(double v) {
    if (!isfinite(v) || fabs(v) < 1e-30) {
        return 0.0;
    }
    return v;
}

void biquad_df2t_stereo_f32(
    float *buf,
    int frames,
    double b0,
    double b1,
    double b2,
    double a1,
    double a2,
    double *state
) {
    double z1_l = state[0];
    double z2_l = state[1];
    double z1_r = state[2];
    double z2_r = state[3];

    for (int i = 0; i < frames; i++) {
        int idx = i * 2;
        double xl = (double)buf[idx];
        double yl = b0 * xl + z1_l;
        z1_l = b1 * xl - a1 * yl + z2_l;
        z2_l = b2 * xl - a2 * yl;
        buf[idx] = (float)yl;

        double xr = (double)buf[idx + 1];
        double yr = b0 * xr + z1_r;
        z1_r = b1 * xr - a1 * yr + z2_r;
        z2_r = b2 * xr - a2 * yr;
        buf[idx + 1] = (float)yr;
    }

    state[0] = flush_denormal(z1_l);
    state[1] = flush_denormal(z2_l);
    state[2] = flush_denormal(z1_r);
    state[3] = flush_denormal(z2_r);
}
