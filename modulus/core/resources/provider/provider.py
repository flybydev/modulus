# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from abc import ABC, abstractmethod


class Provider(ABC):
    def __init__(self):
        self.connected = False

    @abstractmethod
    def connect(self):
        self.connected = True

    def is_connected(self):
        return self.connected
