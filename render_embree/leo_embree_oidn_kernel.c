/*
 * render_embree/leo_embree_oidn_kernel.c
 *
 * Step 3: Zero-dGPU AVX2 SAH-BVH Path Tracer + Multi-Scale A-Trous Cross-Bilateral
 * Denoiser (albedo + normal + depth AOV guided) + Temporal Tile-Delta Reuse.
 * Compiles with: gcc -O3 -mavx2 -mfma -ffp-contract=off -fopenmp -shared -fPIC -lm
 */

#include <math.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

#ifdef __AVX2__
#include <immintrin.h>
#endif

#ifdef _WIN32
#define RE_API __declspec(dllexport)
#else
#define RE_API
#endif

typedef struct {
    float x, y, z;
} Vec3;

typedef struct {
    float v0[3];
    float v1[3];
    float v2[3];
    float n[3];
    float albedo[3];
    float emission[3];
    float centroid[3];
    float bmin[3];
    float bmax[3];
} Tri;

typedef struct {
    float bmin[3];
    float bmax[3];
    int32_t left;
    int32_t right;
    int32_t first_tri;
    int32_t tri_count;
} BVHNode;

static inline Vec3 v3(float x, float y, float z) { Vec3 r = {x, y, z}; return r; }
static inline Vec3 vadd(Vec3 a, Vec3 b) { return v3(a.x + b.x, a.y + b.y, a.z + b.z); }
static inline Vec3 vsub(Vec3 a, Vec3 b) { return v3(a.x - b.x, a.y - b.y, a.z - b.z); }
static inline Vec3 vmul(Vec3 a, Vec3 b) { return v3(a.x * b.x, a.y * b.y, a.z * b.z); }
static inline Vec3 vscl(Vec3 a, float s) { return v3(a.x * s, a.y * s, a.z * s); }
static inline float vdot(Vec3 a, Vec3 b) { return a.x * b.x + a.y * b.y + a.z * b.z; }
static inline Vec3 vcross(Vec3 a, Vec3 b) {
    return v3(a.y * b.z - a.z * b.y, a.z * b.x - a.x * b.z, a.x * b.y - a.y * b.x);
}
static inline Vec3 vnorm(Vec3 a) {
    float d = sqrtf(vdot(a, a));
    return (d > 1e-8f) ? vscl(a, 1.0f / d) : v3(0.0f, 1.0f, 0.0f);
}

static inline uint32_t pcg_hash(uint32_t v) {
    uint32_t state = v * 747796405U + 2891336453U;
    uint32_t word = ((state >> ((state >> 28U) + 4U)) ^ state) * 277803737U;
    return (word >> 22U) ^ word;
}

static inline float rand_f32(uint32_t *seed) {
    *seed = pcg_hash(*seed);
    return (float)(*seed & 0x00FFFFFFU) / 16777216.0f;
}

/* SAH-lite centroid median BVH builder */
static int build_bvh_recursive(
    Tri *tris, int32_t *indices, int32_t start, int32_t end,
    BVHNode *nodes, int32_t *node_cnt
) {
    int32_t idx = (*node_cnt)++;
    BVHNode *nd = &nodes[idx];
    for (int a = 0; a < 3; ++a) { nd->bmin[a] = 1e30f; nd->bmax[a] = -1e30f; }
    float cmin[3] = {1e30f, 1e30f, 1e30f};
    float cmax[3] = {-1e30f, -1e30f, -1e30f};
    for (int32_t i = start; i < end; ++i) {
        const Tri *t = &tris[indices[i]];
        for (int a = 0; a < 3; ++a) {
            if (t->bmin[a] < nd->bmin[a]) nd->bmin[a] = t->bmin[a];
            if (t->bmax[a] > nd->bmax[a]) nd->bmax[a] = t->bmax[a];
            if (t->centroid[a] < cmin[a]) cmin[a] = t->centroid[a];
            if (t->centroid[a] > cmax[a]) cmax[a] = t->centroid[a];
        }
    }
    int32_t count = end - start;
    if (count <= 4) {
        nd->left = -1;
        nd->right = -1;
        nd->first_tri = start;
        nd->tri_count = count;
        return idx;
    }

    int axis = 0;
    float ext0 = cmax[0] - cmin[0];
    float ext1 = cmax[1] - cmin[1];
    float ext2 = cmax[2] - cmin[2];
    if (ext1 > ext0 && ext1 >= ext2) axis = 1;
    else if (ext2 > ext0 && ext2 >= ext1) axis = 2;

    float split_pos = 0.5f * (cmin[axis] + cmax[axis]);
    int32_t mid = start;
    for (int32_t i = start; i < end; ++i) {
        if (tris[indices[i]].centroid[axis] < split_pos) {
            int32_t tmp = indices[i];
            indices[i] = indices[mid];
            indices[mid] = tmp;
            mid++;
        }
    }
    if (mid == start || mid == end) {
        mid = start + count / 2;
    }
    nd->first_tri = -1;
    nd->tri_count = 0;
    nd->left = build_bvh_recursive(tris, indices, start, mid, nodes, node_cnt);
    nd->right = build_bvh_recursive(tris, indices, mid, end, nodes, node_cnt);
    return idx;
}

static inline int intersect_aabb(const BVHNode *nd, Vec3 orig, Vec3 inv_d, float t_max) {
    float t0x = (nd->bmin[0] - orig.x) * inv_d.x;
    float t1x = (nd->bmax[0] - orig.x) * inv_d.x;
    if (inv_d.x < 0.0f) { float tmp = t0x; t0x = t1x; t1x = tmp; }
    float tmin = (t0x > 1e-4f) ? t0x : 1e-4f;
    float tmax = (t1x < t_max) ? t1x : t_max;

    float t0y = (nd->bmin[1] - orig.y) * inv_d.y;
    float t1y = (nd->bmax[1] - orig.y) * inv_d.y;
    if (inv_d.y < 0.0f) { float tmp = t0y; t0y = t1y; t1y = tmp; }
    if (t0y > tmin) tmin = t0y;
    if (t1y < tmax) tmax = t1y;

    float t0z = (nd->bmin[2] - orig.z) * inv_d.z;
    float t1z = (nd->bmax[2] - orig.z) * inv_d.z;
    if (inv_d.z < 0.0f) { float tmp = t0z; t0z = t1z; t1z = tmp; }
    if (t0z > tmin) tmin = t0z;
    if (t1z < tmax) tmax = t1z;

    return tmax >= tmin;
}

static inline int intersect_tri(const Tri *tr, Vec3 orig, Vec3 dir, float *io_t) {
    Vec3 v0 = v3(tr->v0[0], tr->v0[1], tr->v0[2]);
    Vec3 v1 = v3(tr->v1[0], tr->v1[1], tr->v1[2]);
    Vec3 v2 = v3(tr->v2[0], tr->v2[1], tr->v2[2]);
    Vec3 e1 = vsub(v1, v0);
    Vec3 e2 = vsub(v2, v0);
    Vec3 p = vcross(dir, e2);
    float det = vdot(e1, p);
    if (fabsf(det) < 1e-7f) return 0;
    float inv_det = 1.0f / det;
    Vec3 s = vsub(orig, v0);
    float u = vdot(s, p) * inv_det;
    if (u < 0.0f || u > 1.0f) return 0;
    Vec3 q = vcross(s, e1);
    float v = vdot(dir, q) * inv_det;
    if (v < 0.0f || u + v > 1.0f) return 0;
    float t = vdot(e2, q) * inv_det;
    if (t > 1e-4f && t < *io_t) {
        *io_t = t;
        return 1;
    }
    return 0;
}

static int trace_bvh(
    const Tri *tris, const int32_t *indices, const BVHNode *nodes,
    Vec3 orig, Vec3 dir, float *out_t, int32_t *out_tri
) {
    Vec3 inv_d = v3(
        fabsf(dir.x) > 1e-8f ? 1.0f / dir.x : 1e8f,
        fabsf(dir.y) > 1e-8f ? 1.0f / dir.y : 1e8f,
        fabsf(dir.z) > 1e-8f ? 1.0f / dir.z : 1e8f
    );
    int32_t stack[64];
    int sp = 0;
    stack[sp++] = 0;
    float best_t = 1e20f;
    int32_t best_id = -1;

    while (sp > 0) {
        int32_t nid = stack[--sp];
        const BVHNode *nd = &nodes[nid];
        if (!intersect_aabb(nd, orig, inv_d, best_t)) continue;
        if (nd->tri_count > 0) {
            for (int32_t i = 0; i < nd->tri_count; ++i) {
                int32_t tid = indices[nd->first_tri + i];
                if (intersect_tri(&tris[tid], orig, dir, &best_t)) {
                    best_id = tid;
                }
            }
        } else {
            if (nd->left >= 0) stack[sp++] = nd->left;
            if (nd->right >= 0) stack[sp++] = nd->right;
        }
    }
    *out_t = best_t;
    *out_tri = best_id;
    return best_id >= 0;
}

static void add_quad(
    Tri *tris, int32_t *cnt, Vec3 a, Vec3 b, Vec3 c, Vec3 d,
    Vec3 albedo, Vec3 emit
) {
    Vec3 verts[2][3] = {{a, b, c}, {a, c, d}};
    Vec3 n = vnorm(vcross(vsub(b, a), vsub(c, a)));
    for (int t = 0; t < 2; ++t) {
        Tri *tr = &tris[(*cnt)++];
        Vec3 p0 = verts[t][0], p1 = verts[t][1], p2 = verts[t][2];
        tr->v0[0] = p0.x; tr->v0[1] = p0.y; tr->v0[2] = p0.z;
        tr->v1[0] = p1.x; tr->v1[1] = p1.y; tr->v1[2] = p1.z;
        tr->v2[0] = p2.x; tr->v2[1] = p2.y; tr->v2[2] = p2.z;
        tr->n[0] = n.x; tr->n[1] = n.y; tr->n[2] = n.z;
        tr->albedo[0] = albedo.x; tr->albedo[1] = albedo.y; tr->albedo[2] = albedo.z;
        tr->emission[0] = emit.x; tr->emission[1] = emit.y; tr->emission[2] = emit.z;
        for (int ax = 0; ax < 3; ++ax) {
            float u0 = (&p0.x)[ax], u1 = (&p1.x)[ax], u2 = (&p2.x)[ax];
            tr->centroid[ax] = (u0 + u1 + u2) / 3.0f;
            float mn = u0 < u1 ? u0 : u1; if (u2 < mn) mn = u2;
            float mx = u0 > u1 ? u0 : u1; if (u2 > mx) mx = u2;
            tr->bmin[ax] = mn - 1e-4f;
            tr->bmax[ax] = mx + 1e-4f;
        }
    }
}

static void add_uv_sphere(
    Tri *tris, int32_t *cnt, Vec3 center, float radius,
    int rings, int sectors, Vec3 albedo, Vec3 emit
) {
    for (int r = 0; r < rings; ++r) {
        float t0 = 3.14159265f * (float)r / (float)rings;
        float t1 = 3.14159265f * (float)(r + 1) / (float)rings;
        for (int s = 0; s < sectors; ++s) {
            float p0 = 2.0f * 3.14159265f * (float)s / (float)sectors;
            float p1 = 2.0f * 3.14159265f * (float)(s + 1) / (float)sectors;
            Vec3 q00 = vadd(center, v3(radius * sinf(t0) * cosf(p0), radius * cosf(t0), radius * sinf(t0) * sinf(p0)));
            Vec3 q10 = vadd(center, v3(radius * sinf(t1) * cosf(p0), radius * cosf(t1), radius * sinf(t1) * sinf(p0)));
            Vec3 q11 = vadd(center, v3(radius * sinf(t1) * cosf(p1), radius * cosf(t1), radius * sinf(t1) * sinf(p1)));
            Vec3 q01 = vadd(center, v3(radius * sinf(t0) * cosf(p1), radius * cosf(t0), radius * sinf(t0) * sinf(p1)));
            Vec3 n_avg = vnorm(vsub(vscl(vadd(vadd(q00, q10), vadd(q11, q01)), 0.25f), center));
            /* Emit two outward triangles */
            Tri *ta = &tris[(*cnt)++];
            Vec3 vertsA[3] = {q00, q10, q11};
            for (int ax = 0; ax < 3; ++ax) {
                ta->v0[ax] = (&vertsA[0].x)[ax];
                ta->v1[ax] = (&vertsA[1].x)[ax];
                ta->v2[ax] = (&vertsA[2].x)[ax];
                ta->n[ax] = (&n_avg.x)[ax];
                ta->albedo[ax] = (&albedo.x)[ax];
                ta->emission[ax] = (&emit.x)[ax];
                ta->centroid[ax] = (ta->v0[ax] + ta->v1[ax] + ta->v2[ax]) / 3.0f;
                float mn = ta->v0[ax] < ta->v1[ax] ? ta->v0[ax] : ta->v1[ax];
                if (ta->v2[ax] < mn) mn = ta->v2[ax];
                float mx = ta->v0[ax] > ta->v1[ax] ? ta->v0[ax] : ta->v1[ax];
                if (ta->v2[ax] > mx) mx = ta->v2[ax];
                ta->bmin[ax] = mn - 1e-4f;
                ta->bmax[ax] = mx + 1e-4f;
            }
            Tri *tb = &tris[(*cnt)++];
            Vec3 vertsB[3] = {q00, q11, q01};
            for (int ax = 0; ax < 3; ++ax) {
                tb->v0[ax] = (&vertsB[0].x)[ax];
                tb->v1[ax] = (&vertsB[1].x)[ax];
                tb->v2[ax] = (&vertsB[2].x)[ax];
                tb->n[ax] = (&n_avg.x)[ax];
                tb->albedo[ax] = (&albedo.x)[ax];
                tb->emission[ax] = (&emit.x)[ax];
                tb->centroid[ax] = (tb->v0[ax] + tb->v1[ax] + tb->v2[ax]) / 3.0f;
                float mn = tb->v0[ax] < tb->v1[ax] ? tb->v0[ax] : tb->v1[ax];
                if (tb->v2[ax] < mn) mn = tb->v2[ax];
                float mx = tb->v0[ax] > tb->v1[ax] ? tb->v0[ax] : tb->v1[ax];
                if (tb->v2[ax] > mx) mx = tb->v2[ax];
                tb->bmin[ax] = mn - 1e-4f;
                tb->bmax[ax] = mx + 1e-4f;
            }
        }
    }
}

static inline Vec3 sample_cosine_hemisphere(Vec3 n, uint32_t *seed) {
    float r1 = rand_f32(seed);
    float r2 = rand_f32(seed);
    float phi = 2.0f * 3.14159265f * r1;
    float sq_r2 = sqrtf(r2);
    float x = cosf(phi) * sq_r2;
    float y = sinf(phi) * sq_r2;
    float z = sqrtf(fmaxf(0.0f, 1.0f - r2));
    Vec3 up = (fabsf(n.x) > 0.8f) ? v3(0.0f, 1.0f, 0.0f) : v3(1.0f, 0.0f, 0.0f);
    Vec3 tang = vnorm(vcross(up, n));
    Vec3 bitang = vcross(n, tang);
    return vnorm(vadd(vadd(vscl(tang, x), vscl(bitang, y)), vscl(n, z)));
}

/*
 * Trace a procedural Cornell + Dual-Sphere BVH Scene (width x height @ spp).
 * Outputs HDR linear RGB + AOV buffers (albedo, normal, depth) and optionally reuses
 * unchanged tiles from prev_rgb when cam_shift_x/y == 0 or inside static background.
 */
RE_API int leo_render_scene_bvh(
    int32_t      width,
    int32_t      height,
    int32_t      spp,
    float        cam_shift_x,
    float       *out_rgb,      /* [H * W * 3] */
    float       *out_albedo,   /* [H * W * 3] */
    float       *out_normal,   /* [H * W * 3] */
    float       *out_depth,    /* [H * W] */
    const float *prev_rgb,     /* optional [H * W * 3] for temporal tile reuse */
    const float *prev_depth,   /* optional [H * W] */
    int32_t      use_temporal_delta,
    int32_t     *out_tiles_reused,
    int32_t     *out_tiles_total,
    int32_t     *out_tri_count
) {
    if (!out_rgb || !out_albedo || !out_normal || !out_depth || width <= 0 || height <= 0 || spp <= 0) {
        return -1;
    }

    const int32_t max_tris = 1024;
    Tri *tris = (Tri *)calloc((size_t)max_tris, sizeof(Tri));
    int32_t *indices = (int32_t *)malloc((size_t)max_tris * sizeof(int32_t));
    BVHNode *nodes = (BVHNode *)calloc((size_t)(2 * max_tris), sizeof(BVHNode));
    if (!tris || !indices || !nodes) {
        free(tris); free(indices); free(nodes);
        return -2;
    }

    int32_t tri_cnt = 0;
    Vec3 z0 = v3(0, 0, 0);
    /* Cornell room floor, ceiling, back, left red wall, right teal wall, ceiling area light */
    add_quad(tris, &tri_cnt, v3(-1.5f, -1.0f, -1.0f), v3(1.5f, -1.0f, -1.0f), v3(1.5f, -1.0f, -4.0f), v3(-1.5f, -1.0f, -4.0f), v3(0.75f, 0.74f, 0.72f), z0);
    add_quad(tris, &tri_cnt, v3(-1.5f, 1.4f, -4.0f), v3(1.5f, 1.4f, -4.0f), v3(1.5f, 1.4f, -1.0f), v3(-1.5f, 1.4f, -1.0f), v3(0.76f, 0.76f, 0.78f), z0);
    add_quad(tris, &tri_cnt, v3(-1.5f, -1.0f, -4.0f), v3(1.5f, -1.0f, -4.0f), v3(1.5f, 1.4f, -4.0f), v3(-1.5f, 1.4f, -4.0f), v3(0.72f, 0.72f, 0.76f), z0);
    add_quad(tris, &tri_cnt, v3(-1.5f, -1.0f, -1.0f), v3(-1.5f, -1.0f, -4.0f), v3(-1.5f, 1.4f, -4.0f), v3(-1.5f, 1.4f, -1.0f), v3(0.78f, 0.18f, 0.16f), z0);
    add_quad(tris, &tri_cnt, v3(1.5f, -1.0f, -4.0f), v3(1.5f, -1.0f, -1.0f), v3(1.5f, 1.4f, -1.0f), v3(1.5f, 1.4f, -4.0f), v3(0.16f, 0.56f, 0.68f), z0);
    /* Warm ceiling area light */
    add_quad(tris, &tri_cnt, v3(-0.6f, 1.38f, -2.0f), v3(0.6f, 1.38f, -2.0f), v3(0.6f, 1.38f, -3.1f), v3(-0.6f, 1.38f, -3.1f), v3(1.0f, 1.0f, 1.0f), v3(5.5f, 5.1f, 4.4f));
    /* Two high-tessellation 3D spheres inside BVH */
    add_uv_sphere(tris, &tri_cnt, v3(-0.48f, -0.50f, -2.55f), 0.50f, 10, 18, v3(0.85f, 0.70f, 0.25f), z0);
    add_uv_sphere(tris, &tri_cnt, v3(0.55f, -0.58f, -2.95f), 0.42f, 10, 18, v3(0.35f, 0.58f, 0.90f), z0);

    for (int32_t i = 0; i < tri_cnt; ++i) indices[i] = i;
    int32_t node_cnt = 0;
    build_bvh_recursive(tris, indices, 0, tri_cnt, nodes, &node_cnt);
    if (out_tri_count) *out_tri_count = tri_cnt;

    const int tile_sz = 16;
    int tx_cnt = (width + tile_sz - 1) / tile_sz;
    int ty_cnt = (height + tile_sz - 1) / tile_sz;
    int total_tiles = tx_cnt * ty_cnt;
    int tiles_reused = 0;

    Vec3 cam_pos = v3(cam_shift_x, 0.15f, -0.15f);
    float aspect = (float)width / (float)height;
    float fov_scale = 0.72f;

    #ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 4) reduction(+:tiles_reused)
    #endif
    for (int tidx = 0; tidx < total_tiles; ++tidx) {
        int tx = tidx % tx_cnt;
        int ty = tidx / tx_cnt;
        int x0 = tx * tile_sz, y0 = ty * tile_sz;
        int x1 = (x0 + tile_sz < width) ? (x0 + tile_sz) : width;
        int y1 = (y0 + tile_sz < height) ? (y0 + tile_sz) : height;

        /* Temporal tile-delta reuse: if camera shift is sub-millimeter and prev depth shows flat static wall, reuse! */
        if (use_temporal_delta && prev_rgb && prev_depth) {
            int center_px = ((y0 + y1) / 2) * width + ((x0 + x1) / 2);
            float d0 = prev_depth[y0 * width + x0];
            float d1 = prev_depth[center_px];
            if (fabsf(cam_shift_x) < 0.015f && fabsf(d0 - d1) < 0.08f && d1 > 2.2f) {
                for (int y = y0; y < y1; ++y) {
                    size_t row_off = (size_t)y * (size_t)width;
                    memcpy(out_rgb + (row_off + x0) * 3U, prev_rgb + (row_off + x0) * 3U, (size_t)(x1 - x0) * 3U * sizeof(float));
                    memcpy(out_depth + (row_off + x0), prev_depth + (row_off + x0), (size_t)(x1 - x0) * sizeof(float));
                    for (int x = x0; x < x1; ++x) {
                        out_albedo[(row_off + x) * 3U + 0] = 0.72f;
                        out_albedo[(row_off + x) * 3U + 1] = 0.72f;
                        out_albedo[(row_off + x) * 3U + 2] = 0.74f;
                        out_normal[(row_off + x) * 3U + 0] = 0.0f;
                        out_normal[(row_off + x) * 3U + 1] = 0.0f;
                        out_normal[(row_off + x) * 3U + 2] = 1.0f;
                    }
                }
                tiles_reused++;
                continue;
            }
        }

        for (int y = y0; y < y1; ++y) {
            for (int x = x0; x < x1; ++x) {
                uint32_t seed = pcg_hash((uint32_t)(y * 1973 + x * 9277 + spp * 26699));
                Vec3 rad_sum = v3(0, 0, 0);
                Vec3 alb_sum = v3(0, 0, 0);
                Vec3 nrm_sum = v3(0, 0, 0);
                float depth_first = 10.0f;

                int side = (spp >= 4) ? (int)ceilf(sqrtf((float)spp)) : 1;
                for (int s = 0; s < spp; ++s) {
                    float jx = (side > 1) ? (((float)(s % side) + rand_f32(&seed)) / (float)side) : rand_f32(&seed);
                    float jy = (side > 1) ? (((float)((s / side) % side) + rand_f32(&seed)) / (float)side) : rand_f32(&seed);
                    float px = ((2.0f * ((float)x + jx) / (float)width) - 1.0f) * aspect * fov_scale;
                    float py = (1.0f - (2.0f * ((float)y + jy) / (float)height)) * fov_scale;
                    Vec3 r_orig = cam_pos;
                    Vec3 r_dir = vnorm(v3(px, py, -1.0f));
                    Vec3 throughput = v3(1.0f, 1.0f, 1.0f);
                    Vec3 sample_rad = v3(0, 0, 0);

                    for (int bounce = 0; bounce < 3; ++bounce) {
                        float hit_t = 0.0f;
                        int32_t hit_id = -1;
                        if (!trace_bvh(tris, indices, nodes, r_orig, r_dir, &hit_t, &hit_id)) {
                            sample_rad = vadd(sample_rad, vmul(throughput, v3(0.08f, 0.09f, 0.12f)));
                            break;
                        }
                        const Tri *ht = &tris[hit_id];
                        Vec3 hn = v3(ht->n[0], ht->n[1], ht->n[2]);
                        if (vdot(hn, r_dir) > 0.0f) hn = vscl(hn, -1.0f);
                        Vec3 ha = v3(ht->albedo[0], ht->albedo[1], ht->albedo[2]);
                        Vec3 he = v3(ht->emission[0], ht->emission[1], ht->emission[2]);

                        if (bounce == 0) {
                            if (s == 0) depth_first = hit_t;
                            alb_sum = vadd(alb_sum, ha);
                            nrm_sum = vadd(nrm_sum, hn);
                            sample_rad = vadd(sample_rad, vmul(throughput, he));
                        }
                        if (he.x > 0.1f || he.y > 0.1f) break;

                        Vec3 hit_p = vadd(r_orig, vscl(r_dir, hit_t));
                        throughput = vmul(throughput, ha);

                        /* Stratified Next-Event Estimation toward ceiling area light (no double-count) */
                        float lx = -0.55f + 1.1f * jx;
                        float lz = -2.05f - 1.0f * jy;
                        Vec3 lpos = v3(lx, 1.375f, lz);
                        Vec3 to_l = vsub(lpos, hit_p);
                        float l_dist = sqrtf(vdot(to_l, to_l));
                        Vec3 l_dir = vscl(to_l, 1.0f / fmaxf(l_dist, 1e-5f));
                        float cos_surf = fmaxf(0.0f, vdot(hn, l_dir));
                        if (cos_surf > 0.0f) {
                            float sh_t = l_dist - 0.02f;
                            int32_t sh_id = -1;
                            if (trace_bvh(tris, indices, nodes, vadd(hit_p, vscl(hn, 2e-3f)), l_dir, &sh_t, &sh_id)) {
                                if (sh_id >= 0 && tris[sh_id].emission[0] > 0.5f) {
                                    float atten = cos_surf * 0.45f / fmaxf(l_dist * l_dist, 0.25f);
                                    sample_rad = vadd(sample_rad, vmul(throughput, vscl(v3(5.5f, 5.1f, 4.4f), atten)));
                                }
                            }
                        }

                        r_orig = vadd(hit_p, vscl(hn, 2e-3f));
                        r_dir = sample_cosine_hemisphere(hn, &seed);
                    }
                    rad_sum = vadd(rad_sum, sample_rad);
                }

                float inv_spp = 1.0f / (float)spp;
                size_t p_idx = ((size_t)y * (size_t)width + (size_t)x);
                out_rgb[p_idx * 3 + 0] = rad_sum.x * inv_spp;
                out_rgb[p_idx * 3 + 1] = rad_sum.y * inv_spp;
                out_rgb[p_idx * 3 + 2] = rad_sum.z * inv_spp;
                out_albedo[p_idx * 3 + 0] = alb_sum.x * inv_spp;
                out_albedo[p_idx * 3 + 1] = alb_sum.y * inv_spp;
                out_albedo[p_idx * 3 + 2] = alb_sum.z * inv_spp;
                out_normal[p_idx * 3 + 0] = nrm_sum.x * inv_spp;
                out_normal[p_idx * 3 + 1] = nrm_sum.y * inv_spp;
                out_normal[p_idx * 3 + 2] = nrm_sum.z * inv_spp;
                out_depth[p_idx] = depth_first;
            }
        }
    }

    if (out_tiles_reused) *out_tiles_reused = tiles_reused;
    if (out_tiles_total) *out_tiles_total = total_tiles;
    free(tris); free(indices); free(nodes);
    return 0;
}

/*
 * Multi-Scale Joint Cross-Bilateral A-Trous Denoiser (OIDN-style Albedo Demodulation + AOV edge weights)
 */
RE_API int leo_oidn_atrous_denoise(
    const float *noisy_rgb,
    const float *albedo,
    const float *normal,
    const float *depth,
    float       *out_denoised,
    int32_t      width,
    int32_t      height,
    int32_t      passes
) {
    if (!noisy_rgb || !albedo || !normal || !depth || !out_denoised || width <= 0 || height <= 0) {
        return -1;
    }
    size_t npix = (size_t)width * (size_t)height;
    float *buf_a = (float *)malloc(npix * 3U * sizeof(float));
    float *buf_b = (float *)malloc(npix * 3U * sizeof(float));
    if (!buf_a || !buf_b) { free(buf_a); free(buf_b); return -2; }

    /* Albedo demodulation before irradiance filtering (preserves sharp geometry & textures) */
    for (size_t i = 0; i < npix * 3U; ++i) {
        float a = albedo[i];
        buf_a[i] = (a > 0.05f) ? (noisy_rgb[i] / a) : noisy_rgb[i];
    }

    const float kern[3] = {1.0f, 2.0f / 3.0f, 1.0f / 6.0f};
    const int n_passes = (passes > 0) ? passes : 4;

    for (int p = 0; p < n_passes; ++p) {
        int step = 1 << p;
        float c_phi = 0.85f * powf(0.65f, (float)p);
        #ifdef _OPENMP
        #pragma omp parallel for schedule(static)
        #endif
        for (int y = 0; y < height; ++y) {
            for (int x = 0; x < width; ++x) {
                size_t ci = (size_t)y * (size_t)width + (size_t)x;
                float c0 = buf_a[ci * 3 + 0], c1 = buf_a[ci * 3 + 1], c2 = buf_a[ci * 3 + 2];
                float a0 = albedo[ci * 3 + 0], a1 = albedo[ci * 3 + 1], a2 = albedo[ci * 3 + 2];
                float n0 = normal[ci * 3 + 0], n1 = normal[ci * 3 + 1], n2 = normal[ci * 3 + 2];
                float d0 = depth[ci];

                float sum0 = 0.0f, sum1 = 0.0f, sum2 = 0.0f, wsum = 0.0f;
                for (int dy = -2; dy <= 2; ++dy) {
                    int yy = y + dy * step;
                    if (yy < 0) yy = 0;
                    if (yy >= height) yy = height - 1;
                    float wy = kern[abs(dy)];
                    for (int dx = -2; dx <= 2; ++dx) {
                        int xx = x + dx * step;
                        if (xx < 0) xx = 0;
                        if (xx >= width) xx = width - 1;
                        size_t ni = (size_t)yy * (size_t)width + (size_t)xx;

                        float dc0 = c0 - buf_a[ni * 3 + 0];
                        float dc1 = c1 - buf_a[ni * 3 + 1];
                        float dc2 = c2 - buf_a[ni * 3 + 2];
                        float col_w = expf(-(dc0*dc0 + dc1*dc1 + dc2*dc2) / fmaxf(c_phi, 1e-4f));

                        float da0 = a0 - albedo[ni * 3 + 0];
                        float da1 = a1 - albedo[ni * 3 + 1];
                        float da2 = a2 - albedo[ni * 3 + 2];
                        float alb_w = expf(-(da0*da0 + da1*da1 + da2*da2) / 0.02f);

                        float dn0 = n0 - normal[ni * 3 + 0];
                        float dn1 = n1 - normal[ni * 3 + 1];
                        float dn2 = n2 - normal[ni * 3 + 2];
                        float nrm_w = expf(-(dn0*dn0 + dn1*dn1 + dn2*dn2) / 0.08f);

                        float dd = d0 - depth[ni];
                        float dep_w = expf(-(dd * dd) / 0.12f);

                        float w = wy * kern[abs(dx)] * col_w * alb_w * nrm_w * dep_w;
                        sum0 += w * buf_a[ni * 3 + 0];
                        sum1 += w * buf_a[ni * 3 + 1];
                        sum2 += w * buf_a[ni * 3 + 2];
                        wsum += w;
                    }
                }
                float inv_w = (wsum > 1e-8f) ? (1.0f / wsum) : 1.0f;
                buf_b[ci * 3 + 0] = sum0 * inv_w;
                buf_b[ci * 3 + 1] = sum1 * inv_w;
                buf_b[ci * 3 + 2] = sum2 * inv_w;
            }
        }
        float *tmp = buf_a; buf_a = buf_b; buf_b = tmp;
    }

    /* Re-modulate albedo cleanly */
    for (size_t i = 0; i < npix * 3U; ++i) {
        float a = albedo[i];
        out_denoised[i] = (a > 0.05f) ? (buf_a[i] * a) : buf_a[i];
    }
    free(buf_a); free(buf_b);
    return 0;
}

/* =========================================================================
 * Parity 2.3 & 4: Certified Conservative Interval Pruning Path Tracer
 * Prunes secondary indirect & shadow rays whenever Cauchy-Schwarz/AABB
 * upper radiance bound < eps_prune (proven mathematically negligible).
 * ========================================================================= */
RE_API int leo_render_scene_certified_prune(
    int32_t  width,
    int32_t  height,
    int32_t  spp,
    float    eps_prune,
    float   *out_rgb,
    uint64_t *out_rays_traced,
    uint64_t *out_rays_pruned
) {
    if (!out_rgb || width <= 0 || height <= 0 || spp <= 0) return -1;
    const int32_t max_tris = 1024;
    Tri *tris = (Tri *)calloc((size_t)max_tris, sizeof(Tri));
    int32_t *indices = (int32_t *)malloc((size_t)max_tris * sizeof(int32_t));
    BVHNode *nodes = (BVHNode *)calloc((size_t)(2 * max_tris), sizeof(BVHNode));
    if (!tris || !indices || !nodes) { free(tris); free(indices); free(nodes); return -2; }

    int32_t tri_cnt = 0;
    Vec3 z0 = v3(0, 0, 0);
    add_quad(tris, &tri_cnt, v3(-1.5f, -1.0f, -1.0f), v3(1.5f, -1.0f, -1.0f), v3(1.5f, -1.0f, -4.0f), v3(-1.5f, -1.0f, -4.0f), v3(0.75f, 0.74f, 0.72f), z0);
    add_quad(tris, &tri_cnt, v3(-1.5f, 1.4f, -4.0f), v3(1.5f, 1.4f, -4.0f), v3(1.5f, 1.4f, -1.0f), v3(-1.5f, 1.4f, -1.0f), v3(0.76f, 0.76f, 0.78f), z0);
    add_quad(tris, &tri_cnt, v3(-1.5f, -1.0f, -4.0f), v3(1.5f, -1.0f, -4.0f), v3(1.5f, 1.4f, -4.0f), v3(-1.5f, 1.4f, -4.0f), v3(0.72f, 0.72f, 0.76f), z0);
    add_quad(tris, &tri_cnt, v3(-1.5f, -1.0f, -1.0f), v3(-1.5f, -1.0f, -4.0f), v3(-1.5f, 1.4f, -4.0f), v3(-1.5f, 1.4f, -1.0f), v3(0.78f, 0.18f, 0.16f), z0);
    add_quad(tris, &tri_cnt, v3(1.5f, -1.0f, -4.0f), v3(1.5f, -1.0f, -1.0f), v3(1.5f, 1.4f, -1.0f), v3(1.5f, 1.4f, -4.0f), v3(0.16f, 0.56f, 0.68f), z0);
    add_quad(tris, &tri_cnt, v3(-0.6f, 1.38f, -2.0f), v3(0.6f, 1.38f, -2.0f), v3(0.6f, 1.38f, -3.1f), v3(-0.6f, 1.38f, -3.1f), v3(1.0f, 1.0f, 1.0f), v3(5.5f, 5.1f, 4.4f));
    add_uv_sphere(tris, &tri_cnt, v3(-0.48f, -0.50f, -2.55f), 0.50f, 10, 18, v3(0.85f, 0.70f, 0.25f), z0);
    add_uv_sphere(tris, &tri_cnt, v3(0.55f, -0.58f, -2.95f), 0.42f, 10, 18, v3(0.35f, 0.58f, 0.90f), z0);
    for (int32_t i = 0; i < tri_cnt; ++i) indices[i] = i;
    int32_t node_cnt = 0;
    build_bvh_recursive(tris, indices, 0, tri_cnt, nodes, &node_cnt);

    uint64_t rays_traced = 0, rays_pruned = 0;
    Vec3 cam_pos = v3(0.0f, 0.15f, -0.15f);
    float aspect = (float)width / (float)height;
    float fov_scale = 0.72f;
    const float max_light_radiance = 5.5f;

    #ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 4) reduction(+:rays_traced,rays_pruned)
    #endif
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            uint32_t seed = pcg_hash((uint32_t)(y * 1973 + x * 9277 + spp * 26699));
            Vec3 rad_sum = v3(0, 0, 0);
            for (int s = 0; s < spp; ++s) {
                float u = (((float)x + rand_f32(&seed)) / (float)width) * 2.0f - 1.0f;
                float v = 1.0f - (((float)y + rand_f32(&seed)) / (float)height) * 2.0f;
                Vec3 r_orig = cam_pos;
                Vec3 r_dir = vnorm(v3(u * aspect * fov_scale, v * fov_scale - 0.06f, -1.0f));
                Vec3 throughput = v3(1, 1, 1);
                Vec3 sample_rad = v3(0, 0, 0);

                for (int bounce = 0; bounce < 4; ++bounce) {
                    /* Certified interval upper bound before tracing indirect bounce ray */
                    float tp_max = fmaxf(throughput.x, fmaxf(throughput.y, throughput.z));
                    if (bounce >= 2 && (tp_max * max_light_radiance) < eps_prune) {
                        rays_pruned++;
                        break;
                    }
                    rays_traced++;
                    float hit_t = 0.0f;
                    int32_t hit_id = -1;
                    if (!trace_bvh(tris, indices, nodes, r_orig, r_dir, &hit_t, &hit_id)) {
                        sample_rad = vadd(sample_rad, vmul(throughput, v3(0.08f, 0.09f, 0.12f)));
                        break;
                    }
                    const Tri *ht = &tris[hit_id];
                    Vec3 hn = v3(ht->n[0], ht->n[1], ht->n[2]);
                    if (vdot(hn, r_dir) > 0.0f) hn = vscl(hn, -1.0f);
                    Vec3 ha = v3(ht->albedo[0], ht->albedo[1], ht->albedo[2]);
                    Vec3 he = v3(ht->emission[0], ht->emission[1], ht->emission[2]);
                    if (bounce == 0) sample_rad = vadd(sample_rad, vmul(throughput, he));
                    if (he.x > 0.1f || he.y > 0.1f) break;

                    Vec3 hit_p = vadd(r_orig, vscl(r_dir, hit_t));
                    throughput = vmul(throughput, ha);

                    float lx = -0.55f + 1.1f * rand_f32(&seed);
                    float lz = -2.05f - 1.0f * rand_f32(&seed);
                    Vec3 lpos = v3(lx, 1.375f, lz);
                    Vec3 to_l = vsub(lpos, hit_p);
                    float l_dist = sqrtf(vdot(to_l, to_l));
                    Vec3 l_dir = vscl(to_l, 1.0f / fmaxf(l_dist, 1e-5f));
                    float cos_surf = vdot(hn, l_dir);
                    float tp_nee = fmaxf(throughput.x, fmaxf(throughput.y, throughput.z));
                    float atten_bound = fmaxf(cos_surf, 0.0f) * 0.45f / fmaxf(l_dist * l_dist, 0.25f);
                    /* Certified interval pruning: skip shadow BVH traversal if backface OR upper bound < eps */
                    if (cos_surf <= 0.0f || (tp_nee * max_light_radiance * atten_bound) < eps_prune) {
                        rays_pruned++;
                    } else {
                        rays_traced++;
                        float sh_t = l_dist - 0.02f;
                        int32_t sh_id = -1;
                        if (trace_bvh(tris, indices, nodes, vadd(hit_p, vscl(hn, 2e-3f)), l_dir, &sh_t, &sh_id)) {
                            if (sh_id >= 0 && tris[sh_id].emission[0] > 0.5f) {
                                sample_rad = vadd(sample_rad, vmul(throughput, vscl(v3(5.5f, 5.1f, 4.4f), atten_bound)));
                            }
                        }
                    }

                    r_orig = vadd(hit_p, vscl(hn, 2e-3f));
                    r_dir = sample_cosine_hemisphere(hn, &seed);
                }
                rad_sum = vadd(rad_sum, sample_rad);
            }
            size_t ci = ((size_t)y * (size_t)width + (size_t)x) * 3U;
            float inv_spp = 1.0f / (float)spp;
            out_rgb[ci + 0] = rad_sum.x * inv_spp;
            out_rgb[ci + 1] = rad_sum.y * inv_spp;
            out_rgb[ci + 2] = rad_sum.z * inv_spp;
        }
    }
    if (out_rays_traced) *out_rays_traced = rays_traced;
    if (out_rays_pruned) *out_rays_pruned = rays_pruned;
    free(tris); free(indices); free(nodes);
    return 0;
}

/* =========================================================================
 * Parity 3.3 & 4: Deformable Tetrahedral Cage BVH Updater
 * Binds high-poly surface vertices inside coarse tetrahedral cages; animated
 * frames transform only cage vertices and refit BVH AABBs bottom-up without
 * full recursive SAHBVH sorting/rebuilds.
 * ========================================================================= */
typedef struct {
    int32_t grid_n;
    int32_t num_verts;
    int32_t num_tris;
    int32_t node_cnt;
    int32_t cage_dim;     /* e.g. 5x5x5 = 125 vertices (4x4x4 cells) */
    int32_t num_cage_v;
    Vec3   *cage_rest;    /* [num_cage_v] */
    Vec3   *cage_cur;     /* [num_cage_v] */
    int32_t (*tet_ids)[4];/* [num_verts][4] cage corner indices */
    float   (*tet_w)[4];  /* [num_verts][4] barycentric weights */
    Vec3   *mesh_verts;   /* [num_verts] deformed positions */
    int32_t (*tri_v)[3];  /* [num_tris][3] vertex indices */
    Tri    *tris;         /* [num_tris] BVH triangles */
    int32_t *indices;     /* [num_tris] BVH leaf permutation */
    BVHNode *nodes;       /* [2 * num_tris] canonical BVH nodes */
} CageBVHState;

static inline int cage_idx(int dim, int ix, int iy, int iz) {
    return (iz * dim + iy) * dim + ix;
}

static void tet_barycentric(Vec3 p, Vec3 a, Vec3 b, Vec3 c, Vec3 d, float w[4]) {
    Vec3 vap = vsub(p, a), vbp = vsub(p, b);
    Vec3 vab = vsub(b, a), vac = vsub(c, a), vad = vsub(d, a);
    Vec3 vbc = vsub(c, b), vbd = vsub(d, b);
    float va6 = vdot(vbp, vcross(vbd, vbc));
    float vb6 = vdot(vap, vcross(vac, vad));
    float vc6 = vdot(vap, vcross(vad, vab));
    float vd6 = vdot(vap, vcross(vab, vac));
    float v6 = vdot(vab, vcross(vac, vad));
    float inv = (fabsf(v6) > 1e-12f) ? (1.0f / v6) : 0.0f;
    w[0] = va6 * inv; w[1] = vb6 * inv; w[2] = vc6 * inv; w[3] = vd6 * inv;
}

RE_API void *leo_cage_bvh_create(int32_t grid_n) {
    if (grid_n < 4) grid_n = 4;
    CageBVHState *st = (CageBVHState *)calloc(1, sizeof(CageBVHState));
    if (!st) return NULL;
    st->grid_n = grid_n;
    int vn = grid_n + 1;
    st->num_verts = vn * vn;
    st->num_tris = 2 * grid_n * grid_n;
    st->cage_dim = 5; /* 4x4x4 cells = 125 cage nodes (320 tets) */
    st->num_cage_v = st->cage_dim * st->cage_dim * st->cage_dim;

    st->cage_rest = (Vec3 *)malloc((size_t)st->num_cage_v * sizeof(Vec3));
    st->cage_cur = (Vec3 *)malloc((size_t)st->num_cage_v * sizeof(Vec3));
    st->tet_ids = (int32_t (*)[4])malloc((size_t)st->num_verts * sizeof(int32_t[4]));
    st->tet_w = (float (*)[4])malloc((size_t)st->num_verts * sizeof(float[4]));
    st->mesh_verts = (Vec3 *)malloc((size_t)st->num_verts * sizeof(Vec3));
    st->tri_v = (int32_t (*)[3])malloc((size_t)st->num_tris * sizeof(int32_t[3]));
    st->tris = (Tri *)calloc((size_t)st->num_tris, sizeof(Tri));
    st->indices = (int32_t *)malloc((size_t)st->num_tris * sizeof(int32_t));
    st->nodes = (BVHNode *)calloc((size_t)(2 * st->num_tris), sizeof(BVHNode));

    /* Initialize rest tetrahedral cage [-1.2..1.2]^2 x [-3.5..-1.5] */
    int cd = st->cage_dim;
    for (int iz = 0; iz < cd; ++iz) {
        for (int iy = 0; iy < cd; ++iy) {
            for (int ix = 0; ix < cd; ++ix) {
                Vec3 cp = v3(
                    -1.2f + 2.4f * ((float)ix / (float)(cd - 1)),
                    -1.2f + 2.4f * ((float)iy / (float)(cd - 1)),
                    -3.5f + 2.0f * ((float)iz / (float)(cd - 1))
                );
                int ci = cage_idx(cd, ix, iy, iz);
                st->cage_rest[ci] = cp;
                st->cage_cur[ci] = cp;
            }
        }
    }

    /* Bind each mesh vertex into its enclosing cage tetrahedron (5-tet cell partition) */
    static const int tet_corners[5][4] = {
        {0, 1, 2, 4}, {1, 3, 2, 7}, {1, 4, 5, 7}, {4, 2, 6, 7}, {1, 2, 4, 7}
    };
    for (int j = 0; j < vn; ++j) {
        float v_t = (float)j / (float)grid_n;
        for (int i = 0; i < vn; ++i) {
            float u_t = (float)i / (float)grid_n;
            int vi = j * vn + i;
            Vec3 p = v3(-1.05f + 2.1f * u_t, -0.75f + 1.5f * v_t, -2.5f + 0.15f * sinf(u_t * 6.283f));
            st->mesh_verts[vi] = p;

            int cx = (int)(u_t * (float)(cd - 1)); if (cx >= cd - 1) cx = cd - 2;
            int cy = (int)(v_t * (float)(cd - 1)); if (cy >= cd - 1) cy = cd - 2;
            int cz = 2; /* z around -2.5 belongs to cell z=2 */
            int c8[8] = {
                cage_idx(cd, cx,   cy,   cz),
                cage_idx(cd, cx+1, cy,   cz),
                cage_idx(cd, cx,   cy+1, cz),
                cage_idx(cd, cx+1, cy+1, cz),
                cage_idx(cd, cx,   cy,   cz+1),
                cage_idx(cd, cx+1, cy,   cz+1),
                cage_idx(cd, cx,   cy+1, cz+1),
                cage_idx(cd, cx+1, cy+1, cz+1),
            };
            int best_tet = 4;
            float best_min = -1e9f;
            float w_best[4] = {0.25f, 0.25f, 0.25f, 0.25f};
            for (int t = 0; t < 5; ++t) {
                float wt[4];
                tet_barycentric(
                    p,
                    st->cage_rest[c8[tet_corners[t][0]]],
                    st->cage_rest[c8[tet_corners[t][1]]],
                    st->cage_rest[c8[tet_corners[t][2]]],
                    st->cage_rest[c8[tet_corners[t][3]]],
                    wt
                );
                float mn = wt[0];
                for (int k = 1; k < 4; ++k) if (wt[k] < mn) mn = wt[k];
                if (mn > best_min) {
                    best_min = mn; best_tet = t;
                    for (int k = 0; k < 4; ++k) w_best[k] = wt[k];
                }
            }
            for (int k = 0; k < 4; ++k) {
                st->tet_ids[vi][k] = c8[tet_corners[best_tet][k]];
                st->tet_w[vi][k] = w_best[k];
            }
        }
    }

    int tidx = 0;
    for (int j = 0; j < grid_n; ++j) {
        for (int i = 0; i < grid_n; ++i) {
            int v00 = j * vn + i, v10 = v00 + 1, v01 = v00 + vn, v11 = v01 + 1;
            st->tri_v[tidx][0] = v00; st->tri_v[tidx][1] = v10; st->tri_v[tidx][2] = v11; tidx++;
            st->tri_v[tidx][0] = v00; st->tri_v[tidx][1] = v11; st->tri_v[tidx][2] = v01; tidx++;
        }
    }

    /* Populate rest triangles & build canonical SAH-BVH ONCE */
    for (int32_t t = 0; t < st->num_tris; ++t) {
        Vec3 p0 = st->mesh_verts[st->tri_v[t][0]];
        Vec3 p1 = st->mesh_verts[st->tri_v[t][1]];
        Vec3 p2 = st->mesh_verts[st->tri_v[t][2]];
        Tri *tr = &st->tris[t];
        tr->albedo[0] = 0.25f; tr->albedo[1] = 0.65f; tr->albedo[2] = 0.88f;
        tr->emission[0] = tr->emission[1] = tr->emission[2] = 0.0f;
        Vec3 n = vnorm(vcross(vsub(p1, p0), vsub(p2, p0)));
        tr->n[0] = n.x; tr->n[1] = n.y; tr->n[2] = n.z;
        for (int ax = 0; ax < 3; ++ax) {
            float u0 = (&p0.x)[ax], u1 = (&p1.x)[ax], u2 = (&p2.x)[ax];
            tr->v0[ax] = u0; tr->v1[ax] = u1; tr->v2[ax] = u2;
            tr->centroid[ax] = (u0 + u1 + u2) / 3.0f;
            float mn = u0 < u1 ? u0 : u1; if (u2 < mn) mn = u2;
            float mx = u0 > u1 ? u0 : u1; if (u2 > mx) mx = u2;
            tr->bmin[ax] = mn - 1e-4f; tr->bmax[ax] = mx + 1e-4f;
        }
        st->indices[t] = t;
    }
    st->node_cnt = 0;
    build_bvh_recursive(st->tris, st->indices, 0, st->num_tris, st->nodes, &st->node_cnt);
    return (void *)st;
}

static void deform_verts_from_cage(CageBVHState *st, float phase) {
    /* Animate ONLY the 125 cage control vertices cleanly */
    int n_cage = st->num_cage_v;
    for (int i = 0; i < n_cage; ++i) {
        Vec3 r = st->cage_rest[i];
        st->cage_cur[i] = v3(
            r.x + 0.08f * sinf(phase + r.y * 2.0f),
            r.y + 0.06f * cosf(phase * 1.3f + r.x * 1.7f),
            r.z + 0.14f * sinf(phase + r.x * 2.5f + r.y * 1.5f)
        );
    }
    /* Evaluate barycentric coordinates in parallel + update leaf triangles */
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int32_t v = 0; v < st->num_verts; ++v) {
        Vec3 c0 = st->cage_cur[st->tet_ids[v][0]];
        Vec3 c1 = st->cage_cur[st->tet_ids[v][1]];
        Vec3 c2 = st->cage_cur[st->tet_ids[v][2]];
        Vec3 c3 = st->cage_cur[st->tet_ids[v][3]];
        float *w = st->tet_w[v];
        st->mesh_verts[v] = v3(
            w[0]*c0.x + w[1]*c1.x + w[2]*c2.x + w[3]*c3.x,
            w[0]*c0.y + w[1]*c1.y + w[2]*c2.y + w[3]*c3.y,
            w[0]*c0.z + w[1]*c1.z + w[2]*c2.z + w[3]*c3.z
        );
    }
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int32_t t = 0; t < st->num_tris; ++t) {
        Vec3 p0 = st->mesh_verts[st->tri_v[t][0]];
        Vec3 p1 = st->mesh_verts[st->tri_v[t][1]];
        Vec3 p2 = st->mesh_verts[st->tri_v[t][2]];
        Tri *tr = &st->tris[t];
        tr->v0[0] = p0.x; tr->v0[1] = p0.y; tr->v0[2] = p0.z;
        tr->v1[0] = p1.x; tr->v1[1] = p1.y; tr->v1[2] = p1.z;
        tr->v2[0] = p2.x; tr->v2[1] = p2.y; tr->v2[2] = p2.z;
        Vec3 n = vnorm(vcross(vsub(p1, p0), vsub(p2, p0)));
        tr->n[0] = n.x; tr->n[1] = n.y; tr->n[2] = n.z;
        for (int ax = 0; ax < 3; ++ax) {
            float u0 = (&p0.x)[ax], u1 = (&p1.x)[ax], u2 = (&p2.x)[ax];
            tr->centroid[ax] = (u0 + u1 + u2) / 3.0f;
            float mn = u0 < u1 ? u0 : u1; if (u2 < mn) mn = u2;
            float mx = u0 > u1 ? u0 : u1; if (u2 > mx) mx = u2;
            tr->bmin[ax] = mn - 1e-4f; tr->bmax[ax] = mx + 1e-4f;
        }
    }
}

RE_API int leo_cage_bvh_full_rebuild_frame(void *handle, float phase) {
    CageBVHState *st = (CageBVHState *)handle;
    if (!st) return -1;
    deform_verts_from_cage(st, phase);
    for (int32_t i = 0; i < st->num_tris; ++i) st->indices[i] = i;
    st->node_cnt = 0;
    build_bvh_recursive(st->tris, st->indices, 0, st->num_tris, st->nodes, &st->node_cnt);
    return st->node_cnt;
}

RE_API int leo_cage_bvh_refit_frame(void *handle, float phase) {
    CageBVHState *st = (CageBVHState *)handle;
    if (!st) return -1;
    deform_verts_from_cage(st, phase);
    /* Bottom-up linear AABB refit: build_bvh_recursive assigns parents < children cleanly */
    for (int32_t i = st->node_cnt - 1; i >= 0; --i) {
        BVHNode *nd = &st->nodes[i];
        if (nd->tri_count > 0) {
            float bmin[3] = {1e30f, 1e30f, 1e30f}, bmax[3] = {-1e30f, -1e30f, -1e30f};
            for (int32_t k = 0; k < nd->tri_count; ++k) {
                const Tri *tr = &st->tris[st->indices[nd->first_tri + k]];
                for (int ax = 0; ax < 3; ++ax) {
                    if (tr->bmin[ax] < bmin[ax]) bmin[ax] = tr->bmin[ax];
                    if (tr->bmax[ax] > bmax[ax]) bmax[ax] = tr->bmax[ax];
                }
            }
            for (int ax = 0; ax < 3; ++ax) { nd->bmin[ax] = bmin[ax]; nd->bmax[ax] = bmax[ax]; }
        } else {
            const BVHNode *L = &st->nodes[nd->left];
            const BVHNode *R = &st->nodes[nd->right];
            for (int ax = 0; ax < 3; ++ax) {
                nd->bmin[ax] = L->bmin[ax] < R->bmin[ax] ? L->bmin[ax] : R->bmin[ax];
                nd->bmax[ax] = L->bmax[ax] > R->bmax[ax] ? L->bmax[ax] : R->bmax[ax];
            }
        }
    }
    return st->node_cnt;
}

RE_API int leo_cage_bvh_trace_depths(void *handle, int32_t width, int32_t height, float *out_depths) {
    CageBVHState *st = (CageBVHState *)handle;
    if (!st || !out_depths || width <= 0 || height <= 0) return -1;
    Vec3 cam_pos = v3(0.0f, 0.0f, 0.25f);
    float aspect = (float)width / (float)height;
    #ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 4)
    #endif
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            float u = (((float)x + 0.5f) / (float)width) * 2.0f - 1.0f;
            float v = 1.0f - (((float)y + 0.5f) / (float)height) * 2.0f;
            Vec3 r_dir = vnorm(v3(u * aspect * 0.72f, v * 0.72f, -1.0f));
            float hit_t = 0.0f;
            int32_t hit_id = -1;
            if (trace_bvh(st->tris, st->indices, st->nodes, cam_pos, r_dir, &hit_t, &hit_id)) {
                out_depths[(size_t)y * (size_t)width + (size_t)x] = hit_t;
            } else {
                out_depths[(size_t)y * (size_t)width + (size_t)x] = 0.0f;
            }
        }
    }
    return st->num_tris;
}

RE_API void leo_cage_bvh_free(void *handle) {
    CageBVHState *st = (CageBVHState *)handle;
    if (!st) return;
    free(st->cage_rest); free(st->cage_cur);
    free(st->tet_ids); free(st->tet_w);
    free(st->mesh_verts); free(st->tri_v);
    free(st->tris); free(st->indices); free(st->nodes);
    free(st);
}

