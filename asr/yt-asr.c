/* yt-asr: tiny CLI over Telegram's tinyasr (library by dkaraush/tinyasr).
 *   yt-asr lid <pcm.f32> <tinylid.bin> <silero_vad.onnx> <cand,idates>   -> "<lang> <prob>"
 *   yt-asr asr <pcm.f32> <model.tzf> <silero_vad.onnx> <lang> [beam]     -> one JSON array per line: [{"text","start","end"},..]
 * pcm.f32 = mono 16 kHz float32 little-endian (ffmpeg -f f32le -ar 16000 -ac 1). Progress (0..1) goes to stderr. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "tinyasr.h"
#include "tinylid.h"

static uint8_t *slurp(const char *p, size_t *n) {
    FILE *f = fopen(p, "rb"); if (!f) return NULL;
    fseek(f, 0, SEEK_END); long l = ftell(f); fseek(f, 0, SEEK_SET);
    uint8_t *b = malloc(l ? l : 1); if (fread(b, 1, l, f) != (size_t)l) { fclose(f); free(b); return NULL; }
    fclose(f); *n = l; return b;
}

int main(int argc, char **argv) {
    char err[512] = {0};
    if (argc < 6) { fprintf(stderr, "usage: see source\n"); return 2; }
    size_t nb; float *pcm = (float *)slurp(argv[2], &nb); if (!pcm) { fprintf(stderr, "cannot read pcm\n"); return 1; }
    size_t n = nb / sizeof(float);
    if (!strcmp(argv[1], "lid")) {
        size_t lb, vb; uint8_t *lm = slurp(argv[3], &lb), *vad = slurp(argv[4], &vb);
        if (!lm || !vad) { fprintf(stderr, "cannot read lid/vad model\n"); return 1; }
        TinylidModel *m = tinylid_load(lm, lb); if (!m) { fprintf(stderr, "tinylid_load failed\n"); return 1; }
        tinylid_set_vad(m, vad, vb);
        char lang[32] = {0}; float p = 0;
        if (tinylid_detect(m, pcm, n, argv[5], lang, sizeof lang, &p) != 1) { printf("none 0\n"); return 0; }
        printf("%s %.3f\n", lang, p); return 0;
    }
    if (!strcmp(argv[1], "asr") && argc >= 6) {
        tinyasr_models *m = tinyasr_load_file(argv[3], argv[4], err, sizeof err);
        if (!m) { fprintf(stderr, "load: %s\n", err); return 1; }
        tinyasr_set_threads(m, 4);
        unsigned beam = argc > 6 ? (unsigned)atoi(argv[6]) : 0;
        tinyasr_file *f = tinyasr_file_new(m, argv[5], beam, err, sizeof err);
        if (!f) { fprintf(stderr, "file_new: %s\n", err); return 1; }
        size_t step = 16000 * 4;
        for (size_t i = 0; i < n; i += step) {
            tinyasr_file_push(f, pcm + i, (n - i < step) ? n - i : step);
            const char *o; while ((o = tinyasr_file_next(f))) { printf("%s\n", o); fflush(stdout); }
            fprintf(stderr, "%.3f\n", tinyasr_file_progress(f));
        }
        tinyasr_file_finish(f);
        const char *o; while ((o = tinyasr_file_next(f))) { printf("%s\n", o); fflush(stdout); }
        fprintf(stderr, "1.000\n");
        return 0;
    }
    return 2;
}
