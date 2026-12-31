// What ThreadSanitizer is told about the dual-core programs (linked into them; empty words for any other sanitizer).
extern "C" {
char const* tsanOptions() __asm__("__tsan_default_options");
char const* tsanSuppressions() __asm__("__tsan_default_suppressions");

// The first race ends the program with a status of its own.
char const* tsanOptions() { return "halt_on_error=1:exitcode=66:second_deadlock_stack=1"; }

// Kvasir::Health::Check<C>::beats, the SDK's: a volatile word core 1 counts up and core 0's supervisor compares. A data
// race in C++'s terms and none on the chip, where an aligned word is loaded and stored whole (the comment at the
// variable cites the architecture manuals); one writer, and the reader asks only whether it moved. By the variable's
// name, so that nothing else is let through.
char const* tsanSuppressions() { return "race:Kvasir::Health::Check<*>::beats\n"; }
}
