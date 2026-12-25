from itertools import combinations


def get_groups(items, size):
    result = []

    for group in combinations(items, size):
        result.append(list(group))

    return result


class Neuron:

    def __init__(self, threshold, n_excitatory, n_inhibitory=0):
        """
        threshold - порог
        n_excitatory — возбуждающие
        n_inhibitory — тормозящие
        """
        self.threshold = threshold
        self.n_excitatory = n_excitatory
        self.n_inhibitory = n_inhibitory

    def act(self, excitatory, inhibitory=()):
        excitatory = list(excitatory)
        inhibitory = list(inhibitory)

        n_exc = get_groups(excitatory, self.threshold)
        res = 0
        for con in n_exc:
            inside_res = 1
            for item in con:
                inside_res = inside_res and item
            res = res or inside_res

        inh_res = 1
        for item in inhibitory:
            inh_res = inh_res and (not item)

        final_res = inh_res and res

        return int(final_res)

class Network:

    def __init__(self):
        self.n_left = Neuron(threshold=2, n_excitatory=2)
        self.n_right = Neuron(threshold=2, n_excitatory=2, n_inhibitory=1)  
        self.n_f = Neuron(threshold=2, n_excitatory=2)                      

        self.res_left = 0
        self.res_right = 0
        self.res_f = 0

    def step(self, x):
        A = x[0]
        B = x[1]
        C = x[2]
        D = x[3]
        E = x[4]

        new_f = self.n_f.act(excitatory=[self.res_left, self.res_right])
        new_left = self.n_left.act(excitatory=[A, B])
        new_right = self.n_right.act(excitatory=[C, D], inhibitory=[E])

        self.res_left = new_left
        self.res_right = new_right
        self.res_f = new_f

        return self.res_f


net = Network()


x = [
    [1, 1, 1, 1, 0],   
    [1, 1, 1, 1, 0],   
    [1, 1, 1, 1, 1],   
    [1, 1, 1, 1, 0],   
    [0, 1, 1, 1, 0],   
    [1, 1, 1, 1, 0],   
    [0, 0, 0, 0, 0],  
    [0, 0, 0, 0, 0],   
]


for t in range(len(x)):
    y = net.step(x[t])
    print("t =", t + 1, "вход", x[t], "-> ", y)

print("\n------------------------\n")

class Net2:

    def __init__(self):
        self._f = Neuron(threshold=3, n_excitatory=3)
        self.n_right = Neuron(threshold=2, n_excitatory=2, n_inhibitory=1)
        self.n_left = Neuron(threshold=1, n_excitatory=2)

        self.res_f = 0
        self.res_left = 0
        self.res_right = 0
        self.res_third_different = 0

    def step(self, x):

        A = x[0]
        B = x[1]
        C = x[2]
        D = x[3]
        E = x[4]
        F = x[5]

        new_f = self._f.act(excitatory=[self.res_left, self.res_right, F])
        new_left = self.n_left.act(excitatory=[A, B])
        new_right = self.n_right.act(excitatory=[C, D], inhibitory=[E])

        self.res_left = new_left
        self.res_right = new_right
        self.res_f = new_f

        return self.res_f


x2 = [
    [1, 1, 1, 1, 0, 1],
    [1, 1, 1, 1, 0, 1],
    [0, 1, 1, 1, 0, 1],
    [1, 0, 1, 1, 1, 1],
    [1, 0, 1, 1, 1, 0]
]
net2 = Net2()
for t in range(len(x2)):
    y = net2.step(x2[t])
    print("t =", t + 1, "вход", x2[t], "-> ", y)