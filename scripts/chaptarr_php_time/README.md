# Original duration/date interoperability module

These files are original DUMB work under GPL-3.0-only; see [LICENSE](LICENSE).
They replace both PHP implementation files of `sandreas/php-time` in the
verified m4b-tool 0.5.2 PHAR. They are not upstream php-time source and do not
incorporate its implementation. The `Sandreas` namespaces are retained solely
to satisfy the application's existing Composer autoload/API contract.

The implementation was written from public method signatures, public API tests,
actual m4b-tool call sites, and private black-box input/output observations.
Original implementation bodies were not used. The accompanying contract checks
are independently written and require no Composer, PHPUnit, network, or original
dependency. Run them with `php test_contract.php` on PHP 8.2 or newer.

## Supported contract

- Integer and fractional millisecond arithmetic, with the caller's numeric unit
  multiplier. Numeric strings follow PHP arithmetic; invalid numeric inputs
  raise PHP `TypeError`. `add` mutates only its receiver and returns `null`.
- Display truncates fractional milliseconds without changing the stored value.
  Hours do not wrap at 24. `H/h`, `M/m`, `S/s`, `L/l` consume units in format
  order. Uppercase fields have minimum widths 2/2/2/3, lowercase are unpadded.
  Repeated unit fields share the final consumed value, matching observed API
  behavior. Literal percent is `%%`; unsupported/unfinished directives throw.
- Parsing extracts an unsigned timestamp substring. Uppercase `%L` right-pads
  fractional digits to three positions; lowercase `%l` is an integer
  millisecond count. Repeated identical parsing directives are refused.
- `milliseconds`, JSON serialization and string conversion preserve the stored
  numeric value. Clones have independent mutable state.
- PHP serialization preserves numeric state and accepts the observed legacy
  protected-property wire representation, because Symfony's two-hour silence
  cache can contain duration objects from a previous PHAR. Invalid cache fields
  fail rather than being converted to zero or importing arbitrary objects.
- The date adapter inherits native PHP date/time arithmetic and timezone behavior
  and serializes using RFC3339/ATOM without adding fractional seconds.

Only the public scalar units, placeholder names and format constants used by the
shipped application are provided. Legacy internal lookup-table constants are not
part of this replacement's supported surface; no shipped PHAR caller uses them.
Non-finite or integer-overflowing display durations fail explicitly. These are
not useful audiobook timestamps.

Installation must remove **both** original PHP files, retain this source, these
checks and the full GPL license, label the PHAR as modified, and preserve the
original application's and remaining dependencies' notices. This directory
does not itself modify any PHAR or running service.
