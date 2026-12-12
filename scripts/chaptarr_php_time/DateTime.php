<?php
/*
 * Copyright (C) 2026 DUMB contributors
 * SPDX-License-Identifier: GPL-3.0-only
 * Original interoperability adapter; no sandreas/php-time implementation used.
 */

namespace Sandreas\DateTime;

class DateTime extends \DateTime implements \JsonSerializable
{
    public function __toString(): string
    {
        return $this->format(\DateTimeInterface::ATOM);
    }

    public function jsonSerialize(): mixed
    {
        return (string)$this;
    }
}
