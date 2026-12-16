# Copyright (C) 2020 Jochen Keil <jochen.keil@gmail.com> and contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import os
import re
import sys
import glob
import json
import shutil
import copy
import argparse
import numpy as np
import scipy.signal as signal
import matplotlib.pyplot as plt
import scipy.interpolate as interpolate
import xml.etree.ElementTree as ET
from attrdict import AttrDict

import dtlapse.args.help as args_help
from dtlapse.xcoder import XCoder
from dtlapse.xmp.namespace import ns, register_namespace

def find_history(root):
    items = root[0][0].findall('darktable:history', ns)
    if len(items) == 0:
        raise ValueError
    else:
        return items[0]

def get_modversion(operation, xmp):
    with open(xmp, 'rb') as f:
        history = find_history(ET.parse(f).getroot())
        for item in history[0]:
            for tag, value in item.attrib.items():
                if tag == '{' + ns['darktable'] + '}' + 'operation':
                    if value == operation:
                        for tag, value in item.attrib.items():
                            if tag == '{' + ns['darktable'] + '}modversion':
                                return int(value)

def get_description(root):
    for elem in root:
        for e in elem:
            if re.match('{.*}Description', e.tag) is not None:
                return e
    raise ValueError

def get_tags(root):
    tags = []
    try:
        desc = get_description(root)
    except ValueError:
        return tags
    for subject in desc.findall('dc:subject', ns):
        for bag in subject.findall('rdf:Bag', ns):
            for li in bag.findall('rdf:li', ns):
                tags.append(li.text)
    return tags

# return operation params from history stack (usually a base64 string)
def get_params(history, operation):
    if history is not None:
        # reversed is necessary to access the last operation in the history stack
        for item in reversed(history[0]):
            for tag, value in item.attrib.items():
                if tag == '{' + ns['darktable'] + '}' + 'operation':
                    if value == operation:
                        return item.attrib['{' + ns['darktable'] + '}' + 'params']
        raise ValueError
    raise ValueError

DT = '{http://darktable.sf.net/}'

def build_iop_element(iop, num, params, history=None):
    # Copy-append: duplicate the last history item of the target operation
    # so blendop_params, multi_priority etc. are preserved, then replace
    # only num and params. Falls back to a minimal element if the module
    # has no history item yet.
    if history is not None:
        for item in reversed(history[0]):
            if item.attrib.get(DT + 'operation') == iop.operation:
                element = copy.deepcopy(item)
                element.attrib[DT + 'num'] = str(num)
                element.attrib[DT + 'params'] = params
                element.attrib[DT + 'enabled'] = "1"
                if DT + 'multi_name' in element.attrib:
                    element.attrib[DT + 'multi_name'] = 'dtlapse'
                if DT + 'multi_name_hand_edited' in element.attrib:
                    element.attrib[DT + 'multi_name_hand_edited'] = '1'
                return element
    return ET.Element("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li",
                     { DT + "operation": iop.operation
                     , DT + "enabled": "1"
                     , DT + "modversion": str(iop.modversion)
                     , DT + "iop_order": str(iop.iop_order)
                     , DT + "num": str(num)
                     , DT + "params": params
                     })

def load_xmp_tree(xmp_file):
    try:
        with open(xmp_file, 'rb') as xmp:
            tree = ET.parse(xmp)
    except ET.ParseError as e:
        die('Malformed XMP file: ' + xmp_file + ' (' + str(e) + ')')
    except OSError as e:
        die('Cannot read XMP file: ' + xmp_file + ' (' + str(e) + ')')
    try:
        find_history(tree.getroot())
    except (ValueError, IndexError):
        die('Malformed XMP file (no history): ' + xmp_file)
    return tree

# new_params: list of base64 encoded parameters
def write_xmp_files(iop, new_params, xmp_files, dry_run=False):
    # Validate every file before writing any, so a malformed file
    # partway through does not leave a half-written set.
    for xmp_file in xmp_files:
        load_xmp_tree(xmp_file)
    for n, xmp_file in enumerate(xmp_files):
        tree = load_xmp_tree(xmp_file)
        root = tree.getroot()
        history = find_history(root)
        # Derive num and history_end from the actual history count,
        # not by incrementing the stored history_end: if history_end
        # lags behind the count, incrementing it leaves the appended
        # item outside the selected history and darktable ignores it.
        num = len(history[0])
        found = False
        for item in root[0]:
            tag = '{' + ns['darktable'] + '}' + 'history_end'
            if tag in item.attrib:
                item.attrib[tag] = str(num + 1)
                found = True
        if not found:
            die('Malformed XMP file (no history_end): ' + xmp_file)
        element = build_iop_element(iop, num, new_params[n], history)
        history[0].append(element)
        if not dry_run:
            try:
                tree.write(xmp_file, encoding='utf-8', xml_declaration=True)
            except OSError as e:
                die('Cannot write XMP file: ' + xmp_file + ' (' + str(e) + ')')

def die(message):
    print('Error: ' + message, file=sys.stderr)
    sys.exit(1)

def parse_xmp(path):
    try:
        with open(path, 'rb') as f:
            return ET.parse(f).getroot()
    except FileNotFoundError:
        die('XMP file not found: ' + path)
    except ET.ParseError as e:
        die('Malformed XMP file: ' + path + ' (' + str(e) + ')')
    except OSError as e:
        die('Cannot read XMP file: ' + path + ' (' + str(e) + ')')

def main():
    # register XML namespaces
    register_namespace()

    xcoder = XCoder()

    opfilepath = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'iops')

    iops = []
    for opfile in glob.glob(os.path.join(opfilepath, '*.json')):
        try:
            with open(opfile) as f:
                iop = AttrDict(json.load(f))
                for iopdata in iop['iopdata']:
                    if iopdata['smooth'][0:5] == 'eval:':
                        iopdata['smooth'] = eval(iopdata['smooth'][5:])
                    if iopdata['cformat'][0:5] == 'eval:':
                        iopdata['cformat'] = eval(iopdata['cformat'][5:])
                iops.append(iop)
        except Exception as e:
            print('Failed to load ' + opfile + ': ' + str(e))

    parser = argparse.ArgumentParser(description=args_help.parser)

    subparsers = parser.add_subparsers(help=args_help.subparsers,
            dest='operation', required=True)

    for iop in iops:
        parser_iop = subparsers.add_parser(iop.operation, help=iop.help)

        parser_iop.add_argument('--dry-run', dest='dry_run',
                action='store_true', help=args_help.dry_run)
        parser_iop.add_argument('--no-backup', dest='no_backup', default=False,
                action='store_true', help=args_help.no_backup)
        parser_iop.add_argument('--plot', dest='plot', action='store_true',
                help=args_help.plot)
        parser_iop.add_argument('--xmps', dest='xmps', type=str, nargs='+',
                required=False, help=args_help.xmps)
        parser_iop.add_argument('--xmp-folder', dest='xmp_folder', type=str,
                help='folder containing XMP files (sorted by name)')
        parser_iop.add_argument('--keyframes', dest='keyframes', type=str,
                nargs='+', help=args_help.keyframes)
        parser_iop.add_argument('--keyframe-tag', dest='keyframe_tag', type=str,
                default='Keyframe', help=args_help.keyframe_tag)
        parser_iop.add_argument('--interpolation', dest='interp_method',
                type=str, default='quadratic', help=args_help.interpolation)
        parser_iop.add_argument('--smooth', default=False, action='store_true',
                help=args_help.smooth)
        parser_iop.add_argument('--window', type=int, help=args_help.window)
        parser_iop.add_argument('--order', type=int, default=3,
                help=args_help.order)

    args = parser.parse_args()

    picture_xmps = args.xmps
    if args.xmp_folder:
        if picture_xmps:
            die('Give either --xmps or --xmp-folder, not both.')
        if not os.path.isdir(args.xmp_folder):
            die('XMP folder not found: ' + args.xmp_folder)
        picture_xmps = sorted(glob.glob(os.path.join(args.xmp_folder, '*.xmp')))
        if not picture_xmps:
            die('No XMP files in folder: ' + args.xmp_folder)
    elif picture_xmps:
        expanded = []
        for pattern in picture_xmps:
            matches = sorted(glob.glob(pattern))
            expanded.extend(matches if matches else [pattern])
        picture_xmps = expanded
    else:
        die('Give --xmps or --xmp-folder.')
    keyframe_xmps = args.keyframes

    for xmp in picture_xmps + (keyframe_xmps or []):
        if not os.path.isfile(xmp):
            die('XMP file not found: ' + xmp)
    if len(picture_xmps) < 2:
        die('At least two XMP files are required.')

    picture_cparams = []
    keyframe_cparams = []
    keyframe_indices = []

    if not keyframe_xmps:
        keyframe_xmps = []
        for picture_xmp in picture_xmps:
            try:
                tags = get_tags(parse_xmp(picture_xmp))
            except (ValueError, IndexError):
                die('Malformed XMP file (no description/tags): ' + picture_xmp)
            if args.keyframe_tag in tags:
                keyframe_xmps.append(picture_xmp)
        if not keyframe_xmps:
            die('No keyframes found. Tag keyframe images with \''
                + args.keyframe_tag + '\' in darktable, or specify them '
                'with --keyframes.')

    if (picture_xmps[0] != keyframe_xmps[0] or
            picture_xmps[-1] != keyframe_xmps[-1]):
        die('The first and the last XMP must be keyframes. '
            'First: ' + picture_xmps[0] + ', last: ' + picture_xmps[-1])
    min_keyframes = {'quadratic': 3, 'cubic': 4}.get(args.interp_method, 2)
    if len(keyframe_xmps) < min_keyframes:
        die(args.interp_method + ' interpolation requires at least '
            + str(min_keyframes) + ' keyframes, got '
            + str(len(keyframe_xmps))
            + '. Add keyframes or use --interpolation linear.')

    try:
        modversion = get_modversion(args.operation, keyframe_xmps[0])
    except (ValueError, IndexError, ET.ParseError):
        die('Malformed XMP file (no history): ' + keyframe_xmps[0])
    if modversion is None:
        die('Module \'' + args.operation + '\' not found in history of '
            + keyframe_xmps[0] + '. Enable it on the keyframes first.')

    iop = None
    for op in iops:
        if op.operation == args.operation:
            for iopdata in op.iopdata:
                if iopdata.modversion == modversion:
                    iopdata['operation'] = op.operation
                    iop = AttrDict(iopdata)
                    break

    if iop is None:
        die('Unknown modversion ' + str(modversion) + ' for the '
            + args.operation + ' module. This darktable version may be '
            'newer than dtlapse supports; a module definition update '
            'is needed.')

    # store keyframe indices and params independently
    for keyframe_xmp in keyframe_xmps:
        if keyframe_xmp not in picture_xmps:
            die('Keyframe is not in the XMP list: ' + keyframe_xmp)
        try:
            history = find_history(parse_xmp(keyframe_xmp))
            params = get_params(history, iop.operation)
            cparams = xcoder.decode(iop.cformat, params)
        except (ValueError, IndexError, KeyError) as e:
            die('Cannot read ' + iop.operation + ' parameters from '
                + keyframe_xmp + ' (malformed XMP or module missing).')
        keyframe_cparams.append(cparams)
        keyframe_indices.append(picture_xmps.index(keyframe_xmp))

    # Check if there is a boolean for every parameter so that we can decide
    # whether we want the parameter to be interpolated or not
    # We can do this here after the C struct got unpacked. The previous check
    # based on the format string was error prone, because the specification does
    # not necessarily match the amount of values. For details check the `struct`
    # documentation and gitlab issue #4
    if len(iop.smooth) != len(keyframe_cparams[0]):
        die('Module definition mismatch for ' + iop.operation
            + ': definition has ' + str(len(iop.smooth))
            + ' parameters, XMP has ' + str(len(keyframe_cparams[0])) + '.')

    # transpose params lists
    # https://note.nkmk.me/en/python-list-transpose/
    # [[P1, P2, P3, ..], [P1, P2, P3, ..]
    # -> [[P1, P1, ..], [P2, P2, ..], [P3, P3, ..], ..]
    picture_cparams = list(zip(*picture_cparams))
    keyframe_cparams = list(zip(*keyframe_cparams))

    xs = np.linspace(0, len(picture_xmps)-1, len(picture_xmps))
    ys = []

    for n, do_smooth in enumerate(iop.smooth):
        if do_smooth:
            f = interpolate.interp1d(keyframe_indices,
                                     keyframe_cparams[n],
                                     kind=args.interp_method)

            if args.smooth:
                # Savitzky-Golay filter needs two crucial parameters:
                # window size:
                # How many data points are used for smoothing?
                # For maximum smoothing I've decided to incorporate all data points.
                # (Minus one in case of an even size. An odd number is another requirement)
                # polynominal order:
                # The order of 3 was chosen by trying out various factors:
                # https://de.mathworks.com/help/signal/ref/sgolayfilt.html
                # A higher order means less smoothing, however a very low
                # order gives an almost linear curve
                window = args.window
                if window is None:
                    window = len(picture_xmps)
                    if window % 2 == 0:
                        window = window - 1
                elif window % 2 == 0:
                    sys.stderr.write('Window size must be odd!\n')
                    exit(1)

                order = args.order

                ys.append(signal.savgol_filter(f(xs), window, order))

            else:
                ys.append(f(xs))

        else:
            ys.append(len(picture_xmps) * [keyframe_cparams[n][0]])

    if args.plot:
        for n, _ in enumerate(iop.smooth):
            plt.plot(keyframe_indices, keyframe_cparams[n], 'o', xs, ys[n], '-')
        plt.show()
        exit()

    # validate every file before creating backups or writing, so a
    # malformed file does not leave .bkp files behind for a run that
    # never happened
    for xmp in picture_xmps:
        load_xmp_tree(xmp)

    # backup xmp files if not disabled (never on dry-run); keep an
    # existing .bkp, it holds the state before the first run
    if not args.no_backup and not args.dry_run:
        for xmp in picture_xmps:
            if not os.path.exists(xmp + '.bkp'):
                shutil.copy2(xmp, xmp + '.bkp')

    picture_new_cparams = []

    # transpose params lists
    # https://note.nkmk.me/en/python-list-transpose/
    # [[P1, P1, ..], [P2, P2, ..], [P3, P3, ..], ..]
    # -> [[P1, P2, P3, ..], [P1, P2, P3, ..]
    for ps in zip(*ys):
        ps = list(ps)
        # exposure: turn off compensate_exposure_bias (index 5 in
        # modversion 6+), otherwise darktable ignores the exposure
        # value we write and the interpolation has no effect.
        if iop.operation == 'exposure' and len(ps) > 5:
            ps[5] = 0
        picture_new_cparams.append(str(xcoder.encode(iop.cformat, *ps), 'utf-8'))

    write_xmp_files(iop, picture_new_cparams, picture_xmps, args.dry_run)
