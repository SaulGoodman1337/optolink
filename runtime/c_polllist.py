'''
   Copyright 2025 philippoo66
   
   Licensed under the GNU GENERAL PUBLIC LICENSE, Version 3 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       https://www.gnu.org/licenses/gpl-3.0.html

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
'''

import os
import importlib

from c_settings_adapter import settings
from logger_util import logger
import utils


class cPollList:
    def __init__(self):
        """
        Initialisiert die Klasse
        """
        self.items = []
        # community-scripts: phased group poll scheduler
        self.item_phases = []
        self.cycle_groups = {}
        self.num_items = 0
        self.module_date = "0"
        # datapoint metadata cache for /set topics
        self.datapoint_metadata = {}


    def make_list(self, reload = False):
        self.items = []
        self.item_phases = []
        self.cycle_groups = {}
        self.num_items = 0
        self.module_date = "0"
        try:
            # import module where poll list is taken from
            if(os.path.isfile("poll_list.py")):
                listmodule = importlib.import_module('poll_list')
            elif(os.path.isfile("homeassistant_poll_list.py")):
                listmodule = importlib.import_module('homeassistant_adapter')
            else:
                listmodule = importlib.import_module('settings_ini')
            
            # if reload is requested
            if reload:
                listmodule = importlib.reload(listmodule)
            
            # apply poll groups (if exists)
            foreign_groups = getattr(listmodule, "poll_groups", None)
            if foreign_groups is not None:
                self.cycle_groups = foreign_groups
            # make 1-cycle group
            self.cycle_groups["*#1"] = 1

            # apply poll list
            #self.items = listmodule.poll_items
            # Each recurring group gets a deterministic per-transaction
            # phase. This spreads slow groups across cycles instead of
            # creating one large burst every Nth cycle.
            group_tx_ordinal = {}
            last_tx_key = None
            last_was_bytebit = False
            last_phase = 0
            # community-scripts: p300 runtime: GFA_READ 0x6B is VS1-only; the WB2A rejects GFA via P300
            gfa_skipped = 0
            for item in listmodule.poll_items:
                if (not settings.vs1protocol) and any(
                        isinstance(x, str) and x.lower().startswith('gfa:') for x in item[1:]):
                    gfa_skipped += 1
                    continue
                new_item = []
                if item[0] in self.cycle_groups:
                    # is cycle-grouped item
                    new_item.append(item[0])
                    new_item.extend(item[1:])
                elif isinstance(item[0], int):
                    # has numeric cycle
                    key = f"*#{item[0]}"
                    self.cycle_groups[key] = item[0]
                    new_item.append(key)
                    new_item.extend(item[1:])
                else:
                    # no cycle given - set 1
                    new_item.append("*#1")
                    new_item.extend(item[0:])
                
                # make tuple
                new_tuple = tuple(new_item)
                # append to poll items
                self.items.append(new_tuple)

                # Assign one phase per physical transaction. Consecutive
                # byte/bit filters of the same address/length share the
                # phase because do_poll_item reuses the same response.
                group_key = new_tuple[0]
                period = self.cycle_groups[group_key]
                is_bytebit = (
                    len(new_tuple) > 4
                    and isinstance(new_tuple[4], str)
                    and new_tuple[4].lower().startswith('b:')
                )
                tx_key = (group_key, new_tuple[2], new_tuple[3])
                continuation = is_bytebit and last_was_bytebit and tx_key == last_tx_key
                if period > 1:
                    if continuation:
                        phase = last_phase
                    else:
                        ordinal = group_tx_ordinal.get(group_key, 0)
                        phase = ordinal % period
                        group_tx_ordinal[group_key] = ordinal + 1
                else:
                    phase = 0
                self.item_phases.append(phase)
                last_tx_key = tx_key
                last_was_bytebit = is_bytebit
                last_phase = phase

            self.num_items = len(self.items)
            self.module_date = utils.get_module_modified_datetime(listmodule)

            # reset cache
            self.datapoint_metadata = {}

            # apply poll interval if given
            foreign_interval = getattr(listmodule, 'poll_interval', None)
            if foreign_interval is not None:
                settings.poll_interval = foreign_interval

            # infos
            logger.info(f"poll_list made, {self.num_items} items")
            if gfa_skipped:
                logger.warning(f"P300: {gfa_skipped} VS1-only GFA poll items disabled")
        except Exception:
            logger.exception(f"make_list")


    def set_pollcycle(self, group_key:str, value) -> bool:
        if group_key not in self.cycle_groups:
            return False
        try:
            cyc = int(value)
        except:
            return False
        self.cycle_groups[group_key] = cyc
        return True


    def find_datapoint_by_name(self, dpname):
        """Find datapoint configuration by name in poll_list."""
        if not self.items:
            return None
        
        # Check cache first
        if dpname in self.datapoint_metadata:
            return self.datapoint_metadata[dpname]
        
        # Search in poll_list items
        for lstidx in range(self.num_items):
            # (PollCycleGroupKey, Name, DpAddr, Len, [bbFilter,] Scale/Type, Signed)
            item = self.items[lstidx]   

            name = item[1]
            
            if name == dpname:  #TODO case-insesitive?!
                addr = item[2] #if len(item1) > 1 else None
                dlen = item[3] #if len(item1) > 2 else 1
                bbfilter = None
                offset = 0
                if isinstance(item[4], str) and str(item[4]).startswith('b:'):
                    # is bb-filter
                    bbfilter = item[4]
                    offset = 1
                scale_type = item[4 + offset] if len(item) > 4 + offset else None
                signed = item[5 + offset] if len(item) > 5 + offset else False
                metadata = {
                    'addr': addr,
                    'len': dlen,
                    'bbfilter': bbfilter,
                    'scale_type': scale_type,
                    'signed': signed,
                    'list_index': lstidx
                }
                # cache it
                self.datapoint_metadata[name] = metadata
                return metadata
        return None


# === for global use ================
poll_list = cPollList()

# poll_list.make_list()
# print(poll_list.num_items)
# for itm in poll_list.items:
#     print(itm)
