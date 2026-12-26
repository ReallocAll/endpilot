"""Optional ordinary route centerline costs, including a retained real terrain model."""
import asyncio
import base64
from dataclasses import FrozenInstanceError, replace
from fractions import Fraction
from itertools import pairwise
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
import math
import zlib

from endpilot import BlockInteractionGoal, EntityNearGoal, FootGoal, NavigationRegion, NavigationRules, NearXZGoal
from endpilot.block_data import _hashes_for_name
from endpilot.movement import PositionObservation
from endpilot.navigation import _GoalState
import test_navigation_block_face_heuristic as flat
import test_navigation_corrected_hop_contact as prior

RULES = NavigationRules(search_radius=8, vertical_radius=0, max_digs=0, max_placements=0,
                        allow_sprinting=False, allow_swimming=False, allow_parkour=False)
START = (0, 0, 0)
DESTINATION = (4, 0, 0)
BETWEEN = (2., 0., .5)


class RegionGraph(TestCase):
    def plan(self, rules, goal=FootGoal(DESTINATION), limit=500, *, graph_type=flat.FlatGraph):
        graph = graph_type(START, rules)
        return graph.plan(START, _GoalState(goal), limit=limit)

    def test_region_immutable_and_validated_scope(self):
        region = NavigationRegion([2, 0, .5], .1, dimension="overworld", forbidden=True)
        self.assertEqual((region.center, region.dimension), (BETWEEN, 0))
        with self.assertRaises(FrozenInstanceError):
            region.radius = 3
        for kwargs in ({"radius": -1}, {"radius": float("nan")}, {"radius": 1, "extra_cost": -1},
                       {"radius": 1, "extra_cost": float("inf")}, {"radius": 1, "forbidden": "yes"}):
            with self.subTest(kwargs=kwargs), self.assertRaises((ValueError, TypeError)):
                NavigationRegion(BETWEEN, **kwargs)
        for kwargs in ({"max_digs": 1}, {"max_placements": None}, {"allow_sprinting": True},
                       {"allow_swimming": True}, {"allow_parkour": True}, {"allow_open_doors": True},
                       {"open_passages": ((0, 0, 0),)}, {"pressure_passages": (((0, 0, 0), (1, 0, 0)),)}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                replace(RULES, step_regions=(region,), **kwargs)
        with self.assertRaises(TypeError):
            replace(RULES, step_regions=(1,))
        bound = replace(RULES, step_regions=(NavigationRegion(BETWEEN, 1),
                        NavigationRegion(BETWEEN, 1, dimension="nether")))._bind_dimensions(0)
        self.assertEqual(tuple(r.dimension for r in bound.step_regions), (0, 1))
        self.assertEqual(bound._resolve_dimensions(0).step_regions, (bound.step_regions[0],))
        self.assertEqual(bound._resolve_dimensions(2).step_regions, ())

    def test_preserve_ordinary_route_uses_same_scope_without_region_cost(self):
        rules = replace(RULES, preserve_ordinary_route=True)
        self.assertTrue(rules._ordinary_steps_only)
        self.assertEqual(rules.step_regions, ())
        self.assertEqual(rules._resolve_dimensions(0), rules)
        self.assertEqual((self.plan(rules).status, self.plan(rules).cost), ("found", 4))
        graph = flat.FlatGraph(START, rules)
        self.assertIsNone(graph._region_step_cost(START, (2, 0, 0)))
        self.assertIsNone(graph._region_step_cost(START, (0, 1, 0)))
        self.assertEqual(graph._region_step_cost(START, (1, 0, 0)), 0)
        for kwargs in ({"max_digs": 1}, {"max_placements": None}, {"allow_sprinting": True},
                       {"allow_swimming": True}, {"allow_parkour": True}, {"allow_open_doors": True},
                       {"open_passages": ((0, 0, 0),)}, {"pressure_passages": (((0, 0, 0), (1, 0, 0)),)}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "preserve_ordinary_route"):
                replace(rules, **kwargs)
        with self.assertRaises(TypeError):
            replace(RULES, preserve_ordinary_route=1)
        region = NavigationRegion(BETWEEN, .1, forbidden=True)
        with_region = replace(RULES, step_regions=(region,))
        self.assertEqual(self.plan(with_region).nodes,
                         self.plan(replace(with_region, preserve_ordinary_route=True)).nodes)

    def test_hard_intermediate_segment_and_soft_cost_choose_ordinary_detour(self):
        original = self.plan(RULES)
        self.assertEqual((original.status, original.cost), ("found", 4))
        hard = NavigationRegion(BETWEEN, .1, forbidden=True)
        soft = NavigationRegion(BETWEEN, .1, extra_cost=3)
        # Both endpoint centers are outside the region; the edge touches it.
        self.assertFalse(hard._intersects((1.5, 0, .5), (1.5, 0, .5)))
        self.assertFalse(hard._intersects((2.5, 0, .5), (2.5, 0, .5)))
        self.assertTrue(hard._intersects((1.5, 0, .5), (2.5, 0, .5)))
        for region in (hard, soft):
            with self.subTest(region=region):
                rules = replace(RULES, step_regions=(region,))
                plan = self.plan(rules)
                self.assertEqual((plan.status, plan.cost), ("found", 6))
                self.assertEqual(plan.endpoint, DESTINATION)
                graph = flat.FlatGraph(START, rules)
                self.assertEqual(sum(graph._region_step_cost(a, b) for a, b in pairwise(plan.nodes)), 0)
                self.assertNotEqual(plan.nodes, original.nodes)
        rules = replace(RULES, step_regions=(soft, NavigationRegion(BETWEEN, .1, extra_cost=.5)))
        self.assertEqual(rules._region_cost((1.5, 0, .5), (2.5, 0, .5)), Fraction(7, 2))
        self.assertEqual(self.plan(replace(RULES, step_regions=(soft,)), limit=0).status, "budget")

    def test_forbidden_start_and_goal_and_no_route_through_hard_barrier(self):
        for center in ((.5, 0., .5), (4.5, 0., .5)):
            rules = replace(RULES, step_regions=(NavigationRegion(center, .2, forbidden=True),))
            p = self.plan(rules)
            self.assertEqual((p.status, p.nodes), ("unreachable", ()))
        class Corridor(flat.FlatGraph):
            def walk_stance(self, cell):
                return super().walk_stance(cell) and cell[2] == 0
        rules = replace(RULES, step_regions=(NavigationRegion(BETWEEN, .1, forbidden=True),))
        p = self.plan(rules, graph_type=Corridor)
        self.assertEqual((p.status, p.nodes), ("unreachable", ()))
        # Unsupported long/special edges are not silently admitted.
        graph = flat.FlatGraph(START, rules)
        self.assertIsNone(graph._region_step_cost(START, (2, 0, 0)))
        self.assertIsNone(graph._region_step_cost(START, (0, 1, 0)))

    def test_window_handoff_never_accepts_forbidden_exit(self):
        class Corridor(flat.FlatGraph):
            def walk_stance(self, cell):
                return super().walk_stance(cell) and cell[2] == 0
        goal = _GoalState(FootGoal((5, 0, 0)))
        bounded = replace(RULES, search_radius=2)
        graph = Corridor(START, bounded)
        p = graph.plan(START, goal, limit=100, window_origins=frozenset({START}))
        self.assertEqual((p.status, p.endpoint), ("partial", (2, 0, 0)))
        # The boundary cell is legal but the path across the window edge is not.
        blocked = replace(bounded, step_regions=(NavigationRegion((3., 0., .5), .1, forbidden=True),))
        p = Corridor(START, blocked).plan(START, goal, limit=100, window_origins=frozenset({START}))
        self.assertNotIn(p.status, ("partial", "found"))
        self.assertFalse(p.nodes)

    def test_region_does_not_certify_unknown_geometry(self):
        class UnknownCorridor(flat.FlatGraph):
            def walk_stance(self, cell):
                return super().walk_stance(cell) and cell[2] == 0
            def edge(self, source, destination, **kw):
                return None if destination == (2, 0, 0) else super().edge(source, destination, **kw)
        rules = replace(RULES, step_regions=(NavigationRegion((100., 0., 100.), 1, extra_cost=5),))
        p = self.plan(rules, graph_type=UnknownCorridor)
        self.assertEqual((p.status, p.nodes), ("unknown", ()))
        # Feasible-first's unweighted proposal cannot bypass region ranking.
        rules = replace(RULES, step_regions=(NavigationRegion(BETWEEN, .1, extra_cost=3),))
        p = self.plan(rules, NearXZGoal((4, 0), 0))
        q = self.plan(replace(rules, prefer_feasible_ordinary=True), NearXZGoal((4, 0), 0))
        self.assertEqual((p.status, p.cost, p.nodes), (q.status, q.cost, q.nodes))


# Real ordinary survival final observed 2259 terrain crop from seed 202612270002
# terrain SHA256 9a32832a80b741cf1f91871c223218b843ef550966ae7e602579590166de6f45
# (public natural-world block states only). No player data. Both layers are encoded; palette None means
# unobserved, not air. This is a static final-cache model, not live acceptance.
LO = (-755, 51, 460)
HI = (-717, 75, 498)
PALETTE = [None, 138639715, 228538776, 346976229, 558810419, 685383673, 839551077, 1048776783, 1211861802, 1423805714, 1529044762, 1683032592, 1740500456, 1752181952, 2032622302, 2132301324, 2140238030, 2150698529, 2174370418, 2186211206, 2383143704, 2411679686, 2504505247, 2538477610, 2754680827, 2795807027, 2816483885, 2827903781, 2961272235, 3254332437, 3295291654, 3385275638, 3417975282, 3466986257, 3586636954, 3690217760, 3727763636, 3904042049, 3989556902, 4005020328, 4019484648, 4235213173]
CROP = (
    'c-'
    'rlq3wPT#5=NKVxCs@kTNK;1D5X(as7d?(|KM6rlHd$5gZU`aj=+<glUTWYDY%@$0QAvUZBL`k8#gS?Ls>n~!?(@zwp7|YTX^2Ev;'
    'bp<(PpLXpEn%u(DoB%ExB(LPfK^_?a*2QF~6TN?Q+)KxtDluaIS3}w|%menHSpO_}c4HQf+%C_P<Z}6UDRx@7Lq;|H7U{9PrvKYj'
    '`zU@@IdIXqO{%qkA*{n;ea9c^Z99T;?iGe`29U;wSEUZRsoQ1XrEA29ErxzuWm0+j#?|-'
    'Nx+!?)tl(ZFb(9?VQ@eX6MM*C#cAmZ<@=vX|FcFW6aVfCVh8&O5rxj&OB}SH{Y&%NUu*|&BD{@r-11v_-'
    '7Kya|O4*9F4P9{~SQ^+R3LaG}`5Po3=5k{Y*azoc6aoJNqBV&P&?Rar`a({NvjBavkf~8asy@**O&KTo*m(n>Kpp<G#LqiSN&j3k'
    '5$*qqrzKi}_nF+QrgxK9xtiSXwNerR5&R*<xqEFgwrXdVk**nkQero&Bq`v;1kQ*3RiQN833JXmn3(vva=vUW}em?N)Y<D#Mkp(b'
    'Sln?MqRs)c@KeoY%i)79w)Kcxwfv`5Vw4jvLDL4=P^yOeD0|=~Qg&jE}?-%yEB@u=CK*wyRmPX+14gWy;4R#p7PH-pye^qxxz6xU'
    ';0!-(IuBQad~GDDk2FQ?#>&hG=bt8KW@UZM8F<cXw6C$B*Z`3fGrD?-p(6)gtVyWyyImJKy8uyPd~&M&-'
    '#PQ^jSY)zz8NRbj2s&VFR)wrJ<_9^ADb&W*PAHC2J!LvLrNsNy=cccY4}{)+D*S@IU<?qM}nG)KEGTaBfUooi_PbI<S_hKik?Vce'
    'NA;0o%~)gmMD<z?M}<ZT5p)#|z-?0ov(9)2I!F<H-'
    'bJE&tq*tun5T`NtN+0OYnHJ>GN_LIt>yqimV;b~ND6~C9>^$w6RrDJDj9L+B0p)FZuE{=4?Sl5a7oUh<QULPmSS!kIk1Fr6Nevx{'
    '$AJfXIPZ6vYVBC2~+b841^{yYrrxzwFc0NUTRy*s)ovC?slFW9fno;GHcFyg|4RV<I`A^&H=yS|uwjIP1^tdzHKXs$NlE_iQF4?)'
    'JQcZe3w;pZAk2{}wB)xMUp|rc5e@r`v1>0HU=d^CVf9B=uxN55KOFp&OIgV!f(#+gGsJ^w$&M1>)wz+ZAJ(GQwk2|-'
    ';F<8$3bu`Y;sZFN&_tq2_VrbMDt|N02e3m=!*_4)x{bdes;TZ^NtMddM>#o$a#|+KGX#Fwc?ED0^^WD{T+2c9wT*K~JKGWCdeY#;'
    'X+w@pwj>pru{(o<@bDQzLA607e6$H8dUq7d+WD{NNteNFo-bWpc+ec~>OziBEe1V(6QgkNTseGE7m!+rCpK-'
    ';1>BLVvadIS_ou7ctdTTV^r#3%(5RKjga%MA@Hb+$$s*WoF{G3*WY5mMy-+ZmHv?h^@c0VV1ZW}G<XV1pc(izIS{I=Yjp)z*P*D-'
    'H1@wuLsi_a;W&{SP~UK+*D(=<8e@pB6G)Pki&Wv0FzJp;5AGoraO;YQnQGp)R{^t7i1)ADCpYiB>RosmX;68ht%?QAzR%FLUIoh>'
    'VqOzpg#R5E+8PjR#;c;Xp5`=#tGkDX-|Qsv69nrf?Z?7XCAsU(x-rt4`nbD;7j#?r=ielj|1W2i_@|J4RcvsFt!vC-'
    '~Q*E_+EYh#}r=2~YPVd&Dj8TGL<)%V-'
    'RcH^W@Ohb(YuUJ;{<PDgw*p}H@o8{K@<Yl7P3;FLrZQBy@E7Hy_)XuFjqI8wC)W?*aUv5NMMwC@OZ3I3!7?q}NiV@cIUvRWd1<h9'
    '9Ri-ViR&433nBx50JZ~~LOX9#Ojb7JEer&Ru;Ci2aKK|M#by#+vjw4kRjpAw7-qc3Yveq3p2eWf`-'
    'cWY#NH=epsxV~L@GWEKThUzQY9zOyjoaGbnaw1^%F*)qPipV$N;_+4wO&|5jk<;!bq*TNrxH6$v#QO+sMK?SG)voL{XDE}lG9}Kb'
    '`U<@D`rE>TP@999hJs-p-?-JGu|}D3oxIyFgtfg8qUrq8sFZj>`YzBwEbFPlCEMcYpscwZD-7L&+w?$hB-'
    'r<NvyVp&S#pJW{W4+K-'
    'Lq`r&!wQOp$T3jHa`5Q*c~R*||}@QK?MZ7dG9SCbnc|GmR&4c9!tCp06W45DImDT;JCne`%xVeEfJhzV5oGI$Af1nB)0aJLZ1t*V'
    '*QM+OJWgv9n`%ZH1GE=j>o}t{jxc&AGDhB9O*apV<xg^h)jg1TvuQxSpUs?P<8I_Dk8>!|Yr~E4`br*3Mznn_6S%HV)Umutd9b52'
    '$s$8&%A9lRk@&oy)YTQ?|<3*^SoDOr6)MUGGMjY&S5~Ftc5Hzq2Ht-Dk4P?{_Xek933kLOJi>@o!}g-'
    '<|DDS?W)<MRCrfYpm^YGd&*+Hy+Suw%6tn*`b}+P@gW7c5>Dl>eDsMrc&BQP;0F@wvG5M;9M`Wa~;h(yDGJF+DFr|q|~QvCKrvQ#'
    'R@yOnb<inbDhgHDkHmB+xapVxV!#dABp#UayQ6l53gu`Jfob?cG>&$^JoucpLC<FJJk*=oBgfuNOwNUj?HY>#*Gd_qi2_4=7G;Ox'
    ';`FvURPEnQIV+4fa&M)cJ{!`_8J<WN@*pd>U@f%`4_Zv1GRGlh@6KsI-'
    '@;omT~7a&uy>Sj)r4PGuw98=V_%Hf!wSYtLvwIbXQy}R5Oa*u|59(h&{+6@otcdp0@ADw`}~Z&TIE<tE0LR+v>b7zV24rThdu#OW'
    '!-S=CZsn?wc*NX)IPxqoO(lZK-'
    '#Gk9Pe{VrO3+JM(td`7}TB?7?={({ho7uXeqzW{tP=oE6}y^Ds4LdE3kFoQ@Np+E3^2(wD385ABzVap&c>G@FmC+j==Wua$20l{9'
    'WnQ9X^Czhk4NeRMsI>hWu7v^`KX<X!Ny&{CgbX~V67+PN9@rh1=V#+g4?y4geB>;)A)wzytmdv5ld*3BN~(>_wJjh$&bAMXA8b5*'
    't8&f`dV+CH4C!1eCype~)u&ZxCbrSC(rxt{AS*XIpm=RA$eH`mg1c9zkkJ}uKUb}rF^nD$sj!`%h!JuTT8L+j046QOf<?*Bd>duX'
    'Ijmu2T}R$9zHRq_Vpdc)e4$6UswVN!2kv-6kh2=q6AovHEczvDm28>HoSZh<E4Kx?A(v~Dmm?u<MX?NVRRO-5a4J3owiH?EJP-'
    'TYWd<JP>OKP{nMw$<P*KUP|}zAM2_li68D3s9N|(>(m1=4L2kX=68^HZ3h3bsW=dcAi%6B55|CPU~$0lokvB2Xc0%R*0JZOPQVN-'
    'nlpNv|7K;&cm^czs~pT_h(zz+PNkF{N?<of7F#><9N3<*$+pHS6X-'
    'VsihLU8*P}n@;+BE{br6cfQPv!Yhv?)m9ies@mXKNTcSN?o%%>*C$+TI=&eB-nxCEKlL%Ep+bx(TTfwt|(D>E8u(T%GG_;QsH#fv'
    'q6YbKY&IekI%gt;DC~aRHlhOG!Kx5}U^LC9oJO4Gf^Z&V8^rvIhwk>w1^4cGicIHOi?f%2&wL3^9cxval-rLpNS+Y^p)lZ4Ld?k&'
    'KcwawlmvP|f|ET7=m1%vvi=jzbd0PL5zy@*`rghOnf8uB~U2bOy59L!VEfUXBTA!xR4zj95nVlQK2#>~qm(ODAxO!Xe*%e9bK0QU'
    'c?~kPKi>SSN`*w~q+L?Mf#`Tpe7)@iq+tPxHw#%*}skO6&CO7Ktym=rEWoK{jDV8?ndYGLxw311i#HJ5s*Ec{~6lMwJ1`Oo4tJbI'
    'c!6z|xmeg5WqufLF)-TU?UQTT^s<lu%w?N<HpB{48O=1Rp-4DX_D*$aXva>fiW}`l~UGYtP{Aj73Hm&87xLIOnZ#4bb&W+jhIy-x'
    'ao%OVj1wZR(C6i7oJ{}A{O(R__E&m;<v2$PhxePnU+3o!8nDKspocr|U7(u_S)&bv?#jU_n7x!Xm`Bl`*eXobw8BN=%R_>@b7PW4'
    'Ng{HOhuIN)gh;^|vtLak%Vrh9ld!grLcGj$zmbbH(rp;+veA<9%8aD@l>-{8h_G~?u)Xg|Me;9dp4m)p0@$(^q{ubk#vokuco%+-'
    'n?2M!FV*&@7f8~DODSBVI1D8xIMW`NTR8*FHYCtS4A3MwMKsj<Q=W51w{%ErOMr3E2X0`JgYG?WEM~R)Aft~w|wy(@=H_2Nm?6LD'
    '+kl7B#*tvg;)c5%HIr@4BG^4HJ+CgYs_P90Jd1}8FYUer{S0UD(?feO9Q-4F+4r=EIs86x9-'
    '3!vz@Mw3=*tz~2qH!}l_jxmj=5lt{(Q*dlBJp~kHaCr(HxoaXZ5oI?wy%zz_kuOT^meA}wK1{tuY)}H_vh`9+5WG=sHn=OVXYKm+'
    '!?bnXg}^;u3ePpp;5Fh<7fA5=1*BWYh5a%?I1qY8_Q>H`Y;P^2es+#X>yw)?5sP_lAVXF{8}Q^{HbY{oURy1U32;wZ|52sZ)VEPp'
    '-{=Ck8~}r*R1msL~ag)j5cp(iBI=gJJ<O%|5mcT+WOX!E$2Z@<?+RXxH(HLWTovPEq(K2txr4PD0Z&p?cCc`)?Z3!I~Yypg*<Ji^'
    'yxbL6oRG=xAKZrYvD7^g%%7xO=)tUT1{W}>G*q_JJTSdm3`_3c9zl}inUUFhCF2K8VZrP{)s#v*9V1}OFnIq_hE<PDk8OZrX%0lO'
    '0ez7s@wQm{0huI|6%kO=KaKdwA;ewEOnLnV$P<x`A@f5S^QHmudOwpl(sX|c2Jtmr*fJX7*KwulJ_ylGtm;7Ja!Id*K5X{CDHDf6'
    '|!$l2&ysXP^9G}=Q8b5oiDL-*{FT3f6iI@TJo};n}UsXc5cL3XpNnvTYWqD`Rkx^?DK-'
    '^uW+$*HxmulTzpNfH0qr1G1E_eQqXn_rXkPNGjEa7ZmCaiMU&2f;@@zU(j<naV?drJnNcM<Q+al~L@U`@N6U{nmkceT$$c-'
    'S4Ri0jozv?R1w7uy8d@KZbDN&_8mpt{Uh(SQ>g_D=(Iw8(_+h!UsT(Y`P*@3i88qHmSXv`8^m^2zTkPD^O4m(dXF2U7lqRvW<o{{'
    'jG8B=f$(%JkZ>vw!b;|8_?y0n$@9o}RyPf}aY#!v(6YbNB(Q;m>q49mMo)(HU52ZC#XX;tnrLUIRSw@rD*%!}L<I@uDqiBYflvb('
    '=lRR4<KFiZ+J2%9-'
    'AN_gcX;Yi#eOjiay!~XfSVzm}xreQWHqL9~Xz@<_L1>z6Xl_LgJuR0rTM8|}Xq>g)9xZ<tY_YS4+Sx<xETzfp?9Fzj<6ViJhsW7u'
    '^T!A~2enU|!n?EU?YzBv;ZA#%cHTklyo365N6w#I#<6**>*+bNb{h6f5q6ebH=UdLSX^so3oVyBrs7@he?3R0tJP%AYD6}zw=-'
    'QKZSiSjE4L86<!?~hA9rWnX|vhcgYCST#m<|B(Qa?R*JI~q(KPLQHRN`dtQeM$b~#={j8(`Dh_^F8vfIyGve|j)=(`v0w6{e2KaF'
    'hlPy'
)

FEET = (-735.5019267966137, 62.000010375976565, 479.49545097762814)
ACTOR = (-730.1905517578125, 69., 485.9263610839844)
TABLE = (-732, 69, 486)
ORIGINAL_ENDPOINT = (-730, 69, 480)
ALTERNATE_ENDPOINT = (-728, 68, 480)


def actual_model():
    owner, blocks = prior.CorrectedHopContact().fixture()
    blocks._updates.clear()
    data = iter(zlib.decompress(base64.b85decode(CROP)))
    for x in range(LO[0], HI[0]+1):
        for y in range(LO[1], HI[1]+1):
            for z in range(LO[2], HI[2]+1):
                for layer in (0, 1):
                    runtime = PALETTE[next(data)]
                    if runtime is not None:
                        blocks._updates[x, y, z, layer] = runtime
    # Reconstruct the actual accepted report and stopped input from recorded
    # client/independent evidence. Not a synthetic server movement receipt.
    owner.position = (-735.8826904296875, 63.62001037597656, 478.59649658203125)
    owner._position_sequence = 2
    owner._position_observation = PositionObservation(owner.position, "CorrectPlayerMovePrediction", 2)
    owner._server_grounding = (116, True, owner.position,
                              (-.011644624173641205, -.07840000092983246, -.012122801505029202))
    owner._set_input_origin((FEET[0], FEET[1]+1.62, FEET[2]))
    owner._velocity = (0., 0., 0.)
    owner._observed_ground = True
    owner._stop_requested = False
    return owner, blocks


class ActualRegionModel(IsolatedAsyncioTestCase):
    async def test_real_observed_terrain_static_detour_and_cost_tradeoff(self):
        owner, blocks = actual_model()
        rules = replace(RULES, search_radius=16, vertical_radius=8, max_expansions=2048)
        goal = BlockInteractionGoal(TABLE, max_distance=6.7, use_block=True)
        baseline = owner.plan_navigation(blocks, goal, rules)
        self.assertEqual((baseline.status, baseline.cost, baseline.endpoint),
                         ("found", 13, ORIGINAL_ENDPOINT))
        hard = NavigationRegion(ACTOR, 6, forbidden=True)
        hard_rules = replace(rules, step_regions=(hard,))
        p = owner.plan_navigation(blocks, goal, hard_rules)
        self.assertEqual((p.status, p.cost, p.endpoint), ("found", 15, ALTERNATE_ENDPOINT))
        self.assertTrue(p.matches)
        self.assertFalse(p.edits or p.passages)
        def center(p):return p[0]+.5, p[1], p[2]+.5
        self.assertTrue(any(hard._intersects(center(a),center(b)) for a,b in pairwise(baseline.nodes)))
        self.assertFalse(any(hard._intersects(center(a),center(b)) for a,b in pairwise(p.nodes)))
        with patch.object(owner,"_send_typed_input") as send:
            async_plan = await owner.plan_navigation_async(blocks, goal, hard_rules, timeout=10.)
            send.assert_not_called()
        self.assertEqual(p, async_plan)
        soft_rules = replace(rules, step_regions=(hard,NavigationRegion(ACTOR,8,extra_cost=4)))
        soft = await owner.plan_navigation_async(blocks,goal,soft_rules,timeout=10.)
        self.assertEqual((soft.status,soft.cost,soft.endpoint),("found",23,ALTERNATE_ENDPOINT))
        self.assertFalse(any(hard._intersects(center(a),center(b)) for a,b in pairwise(soft.nodes)))
        # Hard eight has no known matched endpoint in this observed window;
        # a safe partial may be returned but never called arrival.
        wider = NavigationRegion(ACTOR,8,forbidden=True)
        q=await owner.plan_navigation_async(blocks,goal,replace(rules,step_regions=(wider,)),timeout=10.)
        self.assertNotEqual(q.status,"found")
        self.assertFalse(q.matches)
        self.assertFalse(any(wider._intersects(center(a),center(b)) for a,b in pairwise(q.nodes)))
        foreign=owner.plan_navigation(blocks,goal,
                       replace(rules,step_regions=(replace(hard,dimension=1),)))
        self.assertEqual((foreign.status,foreign.cost,foreign.nodes,foreign.expanded),
                         (baseline.status,baseline.cost,baseline.nodes,baseline.expanded))


class RegionNativeModel(IsolatedAsyncioTestCase):
    def fixture(self, *, extended=False):
        owner, blocks = flat.natural_model()
        air = _hashes_for_name("minecraft:air",protocol=2259)[0]
        stone = _hashes_for_name("minecraft:stone",protocol=2259)[0]
        for x in (range(-15,17) if extended else range(-8,12)):
            for z in (range(-15,17) if extended else range(-8,9)):
                for y in range(64,71):
                    blocks._updates[x,y,z,0]=stone if y<=65 else air
                    blocks._updates[x,y,z,1]=air
        return owner,blocks

    async def test_region_native_route_and_forbidden_start_no_input(self):
        owner,blocks=self.fixture()
        goal=FootGoal((4,66,0))
        hard=NavigationRegion((2.,66.,.5),.1,forbidden=True)
        rules=replace(RULES,step_regions=(hard,))
        packets=[]
        async def send(packet,before_send=None):
            if before_send:before_send()
            packets.append(packet)
        with patch.object(owner,"_send_typed_input",side_effect=send):
            result=await owner.navigate(blocks,goal,rules,ticks=120,timeout=10.)
        self.assertEqual((result.status,result.stand_position),("reached",goal.position))
        self.assertGreater(result.frames,0)
        self.assertTrue(packets)
        body=[(.5,66.,.5)]+[(p.pos.x,p.pos.y-1.62,p.pos.z) for p in packets]
        self.assertFalse(any(hard._intersects(a,b) for a,b in pairwise(body)))
        owner,blocks=self.fixture()
        rules=replace(RULES,step_regions=(NavigationRegion((.5,66.,.5),.2,forbidden=True),))
        with patch.object(owner,"_send_typed_input") as send:
            result=await owner.navigate(blocks,goal,rules,ticks=120,timeout=10.)
            send.assert_not_called()
        self.assertEqual((result.status,result.frames),("unreachable",0))

    async def test_preserve_route_does_not_take_unannounced_direct_shortcut(self):
        # Complete ordinary synthetic terrain. The hypothetical exposure point
        # is only a geometric comparison, not a live entity or safety proof.
        actor = (6.8, 66., 6.2)
        hazard = NavigationRegion(actor, 6., forbidden=True)
        goal = FootGoal((12, 66, 12))
        for preserve in (False, True):
            with self.subTest(preserve=preserve):
                owner, blocks = self.fixture(extended=True)
                rules = replace(RULES, search_radius=16, vertical_radius=1,
                                max_expansions=2048, preserve_ordinary_route=preserve)
                packets, plans = [], []
                async def send(packet, before_send=None):
                    if before_send:before_send()
                    packets.append(packet)
                with patch.object(owner, "_send_typed_input", side_effect=send):
                    result = await owner.navigate(blocks, goal, rules, ticks=360, timeout=30.,
                                                  on_plan=plans.append)
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
                self.assertEqual(len(plans), 1)
                self.assertEqual(plans[0].rules.step_regions, ())
                self.assertEqual(plans[0].rules.preserve_ordinary_route, preserve)
                self.assertEqual(plans[0].nodes, tuple((0,66,z) for z in range(13))
                                 + tuple((x,66,12) for x in range(1,13)))
                centers = [(x+.5,y,z+.5) for x,y,z in plans[0].nodes]
                self.assertFalse(any(hazard._intersects(a,b) for a,b in pairwise(centers)))
                body = [centers[0]] + [(p.pos.x,p.pos.y-1.62,p.pos.z) for p in packets]
                crosses = any(hazard._intersects(a,b) for a,b in pairwise(body))
                self.assertEqual(crosses, not preserve)
                # This fixture distinguishes the default shortcut from an
                # ordinary L route without asserting a universal motion bound.
                if preserve:
                    self.assertTrue(all(min(abs(x-.5), abs(z-12.5)) < .1 for x,_,z in body))
                else:
                    self.assertLess(min(math.dist(actor,p) for p in body), 1.)

    async def test_preserve_route_stop_uses_existing_release(self):
        owner, blocks = self.fixture(extended=True)
        rules = replace(RULES, search_radius=16, vertical_radius=1,
                        max_expansions=2048, preserve_ordinary_route=True)
        sent = asyncio.Event()
        packets, plans = [], []
        async def send(packet, before_send=None):
            if before_send:before_send()
            packets.append(packet)
            if len(packets) == 5:
                sent.set()
        with patch.object(owner, "_send_typed_input", side_effect=send):
            task = asyncio.create_task(owner.navigate(blocks,FootGoal((12,66,12)),rules,
                                                       ticks=360,timeout=30.,on_plan=plans.append))
            try:
                await asyncio.wait_for(sent.wait(),5.)
                await asyncio.wait_for(owner.stop_moving(),5.)
                result=await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(result.status,"stopped")
        self.assertTrue(plans)
        self.assertIsNone(owner._active_done)
        self.assertIsNone(owner._unconfirmed_ground_release_tick)
        # The normal release contract is neutral input, not proof of rest.
        self.assertEqual((packets[-1].move.x,packets[-1].move.y),(0.,0.))
        self.assertIsNone(result.reason)

    async def test_region_async_terrain_invalidation_remains_read_only(self):
        owner,blocks=self.fixture()
        rules=replace(RULES,step_regions=(NavigationRegion((2.,66.,.5),.1,extra_cost=3),))
        goal=FootGoal((4,66,0))
        b=owner.packets.protocol.binding
        with patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS",1),patch.object(owner,"_send_typed_input") as send:
            work=asyncio.create_task(owner.plan_navigation_async(blocks,goal,rules))
            await asyncio.sleep(0)
            self.assertFalse(work.done())
            blocks._on_packet(owner.packets.protocol.encode(b.UpdateBlockPacket(
                pos=b.BlockPos(x=0,y=65,z=0),runtime_id=_hashes_for_name("minecraft:air",protocol=2259)[0])))
            p=await work
            send.assert_not_called()
        self.assertEqual((p.status,p.nodes),("unknown",()))

    async def test_follow_conflict_rejected_before_input(self):
        owner,blocks=self.fixture()
        rules=replace(RULES,step_regions=(NavigationRegion((2.,66.,.5),.1,extra_cost=3),))
        with patch.object(owner,"_send_typed_input") as send:
            for active, message in ((rules,"step_regions"),(replace(RULES,preserve_ordinary_route=True),
                                                               "preserve_ordinary_route")):
                with self.assertRaisesRegex(ValueError,message):
                    await owner.navigate(blocks,EntityNearGoal(2,1),active,ticks=10,timeout=2.,follow=True)
            send.assert_not_called()
